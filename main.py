"""EffiNews — GitHub Action da EFFISOLVE.

Lê numa caixa IMAP os comunicados das fontes cadastradas (padrão: newsletter
do TOTVS Informa), resume com IA no estilo Telegram (curto, com emojis e links
"Leia mais" do próprio e-mail) e publica no grupo. Um e-mail só é marcado como lido depois que a mensagem chega ao
Telegram; se algo falhar, ele é tentado de novo na próxima execução.

A IA é qualquer provedor com API no padrão OpenAI (chat/completions). Padrão:
Groq (principal) e Google Gemini (reserva), ambos com plano gratuito.

Modos (variáveis de ambiente, preenchidas pelo action.yml):
- normal: processa os e-mails não lidos e publica;
- DRY_RUN=true: só mostra no log o que seria publicado (não envia, não marca);
- DIAGNOSE=true: lista as pastas e onde estão os e-mails do remetente;
- VERIFICAR=true: confere variáveis e secrets e testa IMAP, IA e Telegram
  sem publicar nada.

Copyright (c) 2026 EFFISOLVE. Todos os direitos reservados. Uso permitido
apenas por meio desta GitHub Action; veja o arquivo LICENSE.
"""

from __future__ import annotations

import email
import html
import json
import logging
import os
import re
import sys
import time
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime

import requests
from bs4 import BeautifulSoup
from imapclient import IMAPClient

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("effinews")

TELEGRAM_LIMIT = 4096
MAX_TEXT_FOR_AI = 12000
MAX_LINKS_FOR_AI = 25
AI_TIMEOUT = 60  # segundos por chamada
AI_RETRY_WAITS = [10, 30]  # segundos entre tentativas quando a IA está sobrecarregada
TRANSIENT = (429, 500, 502, 503, 504)

DEFAULT_FROM = "totvsinforma@totvs.com.br"
DEFAULT_FROM_NOME = "TOTVS Informa"
DEFAULT_PUBLICO = "a equipe de TI e sistemas da empresa"
DEFAULT_AI_ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_AI_MODEL = "openai/gpt-oss-120b,openai/gpt-oss-20b"
DEFAULT_AI2_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
DEFAULT_AI2_MODEL = "gemini-flash-latest,gemini-flash-lite-latest"


# --------------------------------------------------------------------------
# Configuração (tudo vem de variáveis; nada fixo do cliente no código)
# --------------------------------------------------------------------------
def env(name: str, default: str | None = None, required: bool = True) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if default is not None:
        return default
    if required:
        raise SystemExit(
            f"Configuração ausente: {name}. Cadastre em Settings > Secrets and variables > "
            "Actions e rode o workflow 'Verificar configuração' para ver o que falta."
        )
    return ""


def env_bool(name: str, default: bool = False) -> bool:
    return env(name, str(default), required=False).lower() in ("1", "true", "sim", "yes")


def endereco_valido(valor: str) -> bool:
    """Remetente tem que ser o endereço completo (nome@dominio.tld).

    Filtrar só por uma palavra como "totvs" pegaria também e-mails falsos
    (phishing) que usam o nome da empresa.
    """
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", valor))


def ler_fontes(texto: str, legado: str) -> list[tuple[str, str]]:
    """Fontes = (endereço exato, nome no aviso), uma por linha: "endereço | nome".

    Sem FONTES, vale TOTVS_FROM_FILTER (ou o padrão do TOTVS Informa).
    """
    fontes: list[tuple[str, str]] = []
    for linha in texto.replace(";", "\n").splitlines():
        linha = linha.strip()
        if not linha or linha.startswith("#"):
            continue
        end, _, nome = linha.partition("|")
        end = end.strip()
        fontes.append((end, nome.strip() or end.split("@")[-1]))
    if not fontes:
        fontes = [(legado, DEFAULT_FROM_NOME if legado == DEFAULT_FROM or not texto else legado)]
    return fontes


def lista(valor: str) -> list[str]:
    return [m.strip() for m in valor.split(",") if m.strip()]


class Config:
    def __init__(self, strict: bool = True) -> None:
        dry = env_bool("DRY_RUN")
        req = strict
        self.imap_host = env("SERVER_IMAP", required=req)
        self.imap_port = int(env("IMAP_PORT", "993"))
        self.email_user = env("EMAIL_USER", required=req)
        self.email_password = env("EMAIL_PASSWORD", required=req)
        self.imap_folder = env("IMAP_FOLDER", "INBOX")
        self.processed_folder = env("IMAP_PROCESSED_FOLDER", "", required=False)

        # fontes de avisos: uma por linha, "endereço exato | nome que aparece no aviso"
        legado = env("TOTVS_FROM_FILTER", DEFAULT_FROM)
        self.fontes = ler_fontes(env("FONTES", "", required=False), legado)
        # remetente extra só para testes (ex.: a TI encaminhando uma newsletter).
        # A mensagem sai marcada como TESTE. Deixe vazio em produção.
        self.test_filter = env("TESTE_FROM_FILTER", "", required=False)
        if strict:
            origem = "FONTES" if env("FONTES", "", required=False) else "TOTVS_FROM_FILTER"
            for nome, valor in [(origem, f) for f, _ in self.fontes] + [("TESTE_FROM_FILTER", self.test_filter)]:
                if valor and not endereco_valido(valor):
                    raise SystemExit(
                        f"{nome}: '{valor}' não é um endereço completo. Use o e-mail exato do "
                        "remetente (ex.: totvsinforma@totvs.com.br); filtrar só pelo nome "
                        "deixaria passar e-mails falsos."
                    )
        self.senders = [f for f, _ in self.fontes] + ([self.test_filter] if self.test_filter else [])

        self.max_emails = int(env("MAX_EMAILS", "10"))
        self.dry_run = dry
        # só para teste: inclui e-mails já lidos (os mais recentes). Nunca vale
        # fora do dry_run, para não reenviar e-mails antigos ao grupo.
        self.include_seen = dry and env_bool("INCLUDE_SEEN")

        self.telegram_token = env("TELEGRAM_BOT_TOKEN", required=req and not dry)
        self.telegram_chat = env("TELEGRAM_ID", required=req and not dry)

        self.publico = env("PUBLICO", DEFAULT_PUBLICO)

        # IA principal (padrão Groq) e reserva (padrão Gemini), de empresas diferentes.
        # Cada provedor só entra se a chave existir.
        self.ai_key = env("AI_API_KEY", "", required=False)
        self.ai_endpoint = env("AI_ENDPOINT", DEFAULT_AI_ENDPOINT)
        self.ai_models = lista(env("AI_MODEL", DEFAULT_AI_MODEL))
        self.ai2_key = env("AI2_API_KEY", "", required=False)
        self.ai2_endpoint = env("AI2_ENDPOINT", DEFAULT_AI2_ENDPOINT)
        self.ai2_models = lista(env("AI2_MODEL", DEFAULT_AI2_MODEL))
        # "AI,AI2" (padrão) ou "AI2,AI" para tentar o reserva primeiro
        self.ai_order = [o.upper() for o in lista(env("AI_ORDEM", "AI,AI2"))]
        # modelo que falhar por sobrecarga/demora fica pausado por este tempo (0 desliga)
        self.ai_pause_min = int(env("AI_PAUSA_MIN", "120"))

    def ai_providers(self, all_: bool = False) -> list[tuple[str, str, str, list[str]]]:
        """(nome, endpoint, chave, modelos) na ordem em que são tentados."""
        providers = {
            "AI": (self.ai_endpoint, self.ai_key, self.ai_models),
            "AI2": (self.ai2_endpoint, self.ai2_key, self.ai2_models),
        }
        order = [o for o in self.ai_order if o in providers]
        order += [o for o in providers if o not in order]  # nenhum provedor fica de fora
        return [(o, *providers[o]) for o in order if all_ or providers[o][1]]

    def fonte_de(self, sender: str) -> tuple[str, bool] | None:
        """(nome da fonte, é_teste) se o endereço do remetente for idêntico ao de
        uma fonte (ou ao de teste); None caso contrário."""
        addr = parseaddr(sender)[1].strip().lower()
        for end, nome in self.fontes:
            if addr == end.lower():
                return nome, False
        if self.test_filter and addr == self.test_filter.lower():
            return self.fontes[0][1], True
        return None


# --------------------------------------------------------------------------
# Leitura do e-mail
# --------------------------------------------------------------------------
def decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # cabeçalho malformado
        return value


def get_body(msg: Message) -> tuple[str, str]:
    """Devolve (texto_plano, html) do e-mail."""
    plain, rich = "", ""
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart":
            continue
        if part.get("Content-Disposition", "").lower().startswith("attachment"):
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except LookupError:
            text = payload.decode("utf-8", errors="replace")
        ctype = part.get_content_type()
        if ctype == "text/plain" and not plain:
            plain = text
        elif ctype == "text/html" and not rich:
            rich = text
    return plain, rich


SKIP_LINK = re.compile(
    r"unsubscribe|descadastr|optout|opt-out|preferenc|privacidade|privacy|"
    r"cancel\w* (sua )?(assinatura|inscri)|remover (da lista|inscri)|"
    r"facebook|instagram|linkedin|twitter|youtube|x\.com|whatsapp|mailto:|tel:|"
    r"visualizar no navegador|view in browser|webversion",
    re.I,
)
EMAIL_ADDR = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


def html_to_text_and_links(rich: str) -> tuple[str, list[tuple[str, str]]]:
    soup = BeautifulSoup(rich, "html.parser")
    for tag in soup(["script", "style", "head", "title", "meta"]):
        tag.decompose()

    links: list[tuple[str, str]] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        label = " ".join(a.get_text(" ", strip=True).split())
        if not label:  # botão/banner em imagem: usa o texto alternativo
            img = a.find("img", alt=True)
            label = img["alt"].strip() if img else ""
        if not label:  # ícone sem texto (rede social, logo): não é "leia mais"
            continue
        if not href.startswith("http") or SKIP_LINK.search(href + " " + label):
            continue
        if href in seen:
            continue
        seen.add(href)
        links.append((label, href))

    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text, links


# --------------------------------------------------------------------------
# Resumo por IA, no estilo Telegram
# --------------------------------------------------------------------------
PROMPT = """Você transforma comunicados recebidos por e-mail (fonte: {fonte}) em avisos
curtos de Telegram para {publico}.

Responda SOMENTE com um JSON neste formato:
{{
  "emoji": "um emoji que represente o tema do e-mail",
  "titulo": "título curto e claro, até 80 caracteres",
  "itens": [
    {{"emoji": "emoji do tópico", "texto": "frase curta e direta", "link": 3}}
  ],
  "acao": "o que a equipe precisa fazer e até quando, ou string vazia"
}}

Regra principal: use SOMENTE informações escritas no e-mail. Não deduza, não complete e
não dê conselhos próprios. Nunca crie datas, prazos, números, produtos ou recomendações
que não estejam no texto. Se o e-mail for curto, gere poucos itens (1 ou 2 está ótimo);
é melhor um aviso curto e fiel do que um aviso completo e inventado.

Regras:
- Português do Brasil, linguagem simples e direta. No máximo 5 itens, cada um com até 200 caracteres.
- Não repita no item o que já está no título.
- Cada item deve ter um emoji que ajude a leitura (ex.: 🚀 lançamento, 🔧 atualização,
  ⚖️ legislação/fiscal, 📅 evento ou prazo, 🎓 curso/webinar, ⚠️ alerta, 💡 dica).
- "link" é o NÚMERO do link da lista fornecida que leva àquele assunto ("leia mais",
  "saiba mais", "inscreva-se", "acesse" etc.). Use null se nenhum link corresponder.
  Nunca invente números fora da lista.
- Cada número de link aparece em no máximo um item (o mais relacionado a ele).
- Destaque o que exige ação: atualização, prazo, mudança legal ou fiscal, fim de suporte, evento com data.
- "acao" só pode ser preenchida se o próprio e-mail pedir uma ação ou citar um prazo;
  caso contrário, deixe string vazia.
- Ignore rodapé, propaganda genérica, redes sociais e descadastro. Não invente informações.
- Não use Markdown nem HTML nos textos."""


def ask_ai(cfg: Config, subject: str, text: str, links: list[tuple[str, str]],
           fonte: str = DEFAULT_FROM_NOME) -> dict | None:
    if not cfg.ai_providers():
        log.warning("AI_API_KEY e AI2_API_KEY ausentes: enviando sem resumo de IA.")
        return None

    link_list = "\n".join(
        f"[{i}] {label[:100]}" for i, (label, _) in enumerate(links[:MAX_LINKS_FOR_AI], 1)
    ) or "(nenhum link)"
    # a IA não precisa de endereços de e-mail (ex.: o do destinatário no rodapé)
    text = EMAIL_ADDR.sub("[e-mail]", text)
    user = (
        f"Assunto: {subject}\n\nLinks disponíveis:\n{link_list}\n\n"
        f"Conteúdo do e-mail:\n{text[:MAX_TEXT_FOR_AI]}"
    )
    messages = [
        {"role": "system", "content": PROMPT.format(publico=cfg.publico, fonte=fonte)},
        {"role": "user", "content": user},
    ]
    # Cada provedor aceita vários modelos separados por vírgula. Se um modelo
    # estiver sobrecarregado (429/5xx), demorar ou não existir (404), passa para
    # o próximo; esgotado o provedor principal, tenta o reserva.
    # Modelo que falhou por sobrecarga ou demora fica pausado (AI_PAUSA_MIN) e é
    # pulado direto, nesta execução e nas próximas, para não atrasar o fluxo.
    # Se todos estiverem pausados, tenta todos mesmo assim antes do resumo simples.
    for ignore_pause in (False, True):
        tried = False
        for _, endpoint, key, models in cfg.ai_providers():
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
            for model in models:
                if not ignore_pause and model_paused(model):
                    continue
                tried = True
                data, transient = _ask_model(endpoint, headers, model, messages)
                if data:
                    resume_model(model)
                    return data
                if transient:
                    pause_model(model, cfg.ai_pause_min)
        if tried:
            return None
        log.info("Todas as IAs estão pausadas; tentando mesmo assim.")
    return None


# --- pausa de modelos que falham (estado guardado no cache do Actions) ------
_pauses: dict[str, float] | None = None


def _state_file() -> str:
    return env("AI_STATE_FILE", ".effinews-ia.json")


def _load_pauses() -> dict[str, float]:
    global _pauses
    if _pauses is None:
        try:
            with open(_state_file(), encoding="utf-8") as fh:
                _pauses = {k: float(v) for k, v in json.load(fh).items()}
        except Exception:  # sem arquivo (primeira execução) ou arquivo inválido
            _pauses = {}
    return _pauses


def _save_pauses() -> None:
    now = time.time()
    data = {k: v for k, v in _load_pauses().items() if v > now}
    try:
        with open(_state_file(), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    except OSError as exc:
        log.warning("Não gravou %s: %s", _state_file(), exc)


def model_paused(model: str) -> bool:
    until = _load_pauses().get(model, 0)
    if until > time.time():
        log.info("IA %s pausada por falhas recentes (mais %d min); pulando.",
                 model, (until - time.time()) // 60 + 1)
        return True
    return False


def pause_model(model: str, minutes: int) -> None:
    if minutes <= 0:
        return
    _load_pauses()[model] = time.time() + minutes * 60
    _save_pauses()
    log.warning("IA %s pausada por %d min; as próximas execuções vão direto ao próximo modelo.",
                model, minutes)


def resume_model(model: str) -> None:
    if _load_pauses().pop(model, None) is not None:
        _save_pauses()


def _ask_model(endpoint: str, headers: dict, model: str, messages: list) -> tuple[dict | None, bool]:
    """Devolve (resumo, falha_temporária). Falha temporária = sobrecarga/limite/demora."""
    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": messages,
    }
    try:
        # 429/5xx do plano gratuito costumam ser momentâneos: tenta de novo antes de desistir
        for attempt, wait in enumerate(AI_RETRY_WAITS + [None], 1):
            resp = requests.post(endpoint, headers=headers, json=payload, timeout=AI_TIMEOUT)
            if resp.status_code not in TRANSIENT or wait is None:
                break
            log.info("IA %s respondeu %s (tentativa %d); nova tentativa em %ds.",
                     model, resp.status_code, attempt, wait)
            time.sleep(wait)
        if resp.status_code != 200:
            log.warning("IA %s respondeu %s: %s", model, resp.status_code, resp.text[:300])
            return None, resp.status_code in TRANSIENT
        content = resp.json()["choices"][0]["message"]["content"]
        match = re.search(r"\{.*\}", content, re.S)  # tolera texto em volta do JSON
        data = json.loads(match.group(0) if match else content)
        if not isinstance(data, dict) or not data.get("itens"):
            log.warning("IA %s devolveu JSON sem itens: %s", model, content[:300])
            return None, False
        log.info("Resumo gerado pela IA %s.", model)
        return data, False
    except requests.RequestException as exc:  # demora ou conexão: falha temporária
        log.warning("Falha no resumo de IA (%s): %s", model, exc)
        return None, True
    except Exception as exc:  # a falha da IA não pode travar o envio
        log.warning("Falha no resumo de IA (%s): %s", model, exc)
        return None, False


def fallback_summary(subject: str, text: str) -> dict:
    header = re.compile(r"^(de|from|para|to|cc|enviad[ao]|sent|assunto|subject|data|date)\s*:", re.I)
    lines = [
        ln for ln in text.splitlines()
        if len(ln) > 40 and "@" not in ln and not header.match(ln.strip())
    ][:4]
    return {
        "emoji": "📰",
        "titulo": subject,
        "itens": [{"emoji": "▫️", "texto": ln[:220], "link": None} for ln in lines],
        "acao": "",
        "sem_ia": True,
    }


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------
# Assinatura do produto: fixa de propósito (não é configuração do cliente).
ASSINATURA = '<i>🤖 EffiNews · <a href="https://effisolve.com.br">EFFISOLVE</a></i>'

READ_MORE = re.compile(r"leia|saiba|confira|acesse|veja|inscrev|participe|baixe|assista|clique", re.I)


def a_tag(href: str, label: str) -> str:
    return f'<a href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'


def build_message(
    summary: dict, subject: str, date: str, links: list[tuple[str, str]], test: bool = False,
    fonte: str = DEFAULT_FROM_NOME,
) -> str:
    esc = html.escape
    title = str(summary.get("titulo") or subject).strip()
    parts = ["🧪 <b>TESTE</b> — mensagem de teste do EffiNews"] if test else []
    parts.append(f"{summary.get('emoji') or '📰'} <b>{esc(title)}</b>")
    meta = f"🏷 {esc(fonte)}" + (f" · 🗓 {esc(date)}" if date else "")
    parts += [f"<i>{meta}</i>", ""]

    used: set[int] = set()
    for item in summary.get("itens", [])[:5]:
        texto = str(item.get("texto", "")).strip()
        if not texto:
            continue
        line = f"{item.get('emoji') or '▫️'} {esc(texto)}"
        n = item.get("link")
        if isinstance(n, int) and 1 <= n <= len(links) and n not in used:
            line += f"\n   👉 {a_tag(links[n - 1][1], 'Leia mais')}"
            used.add(n)
        parts += [line, ""]
    if parts[-1] == "":
        parts.pop()

    acao = str(summary.get("acao") or "").strip()
    if acao:
        parts += ["", f"⚠️ <b>Ação:</b> {esc(acao)}"]

    # garante os "leia mais" do e-mail mesmo que a IA não os tenha associado
    extras = [
        (i, lb, hr) for i, (lb, hr) in enumerate(links, 1)
        if i not in used and READ_MORE.search(lb)
    ][: max(0, 3 - len(used))]
    if not used and not extras:
        extras = [(i, lb, hr) for i, (lb, hr) in enumerate(links, 1)][:2]
    if extras:
        parts.append("")
        if len(extras) == 1 and not used:
            parts.append(f"👉 {a_tag(extras[0][2], 'Leia mais')}")
        else:
            parts += [f"🔗 {a_tag(hr, lb[:60])}" for _, lb, hr in extras]

    if summary.get("sem_ia"):
        parts += ["", "<i>ℹ️ Resumo automático indisponível no momento; trechos do e-mail original.</i>"]

    signature = "\n\n" + ASSINATURA
    message = "\n".join(parts)
    limit = TELEGRAM_LIMIT - len(signature)
    if len(message) > limit:  # corta por linha para não quebrar tags HTML
        out, size = [], 0
        for line in parts:
            if size + len(line) + 1 > limit - 5:
                break
            out.append(line)
            size += len(line) + 1
        message = "\n".join(out) + "\n…"
    return message + signature


def telegram(cfg: Config, method: str, payload: dict) -> tuple[int, dict]:
    resp = requests.post(
        f"https://api.telegram.org/bot{cfg.telegram_token}/{method}", json=payload, timeout=30
    )
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    return resp.status_code, data


def send_telegram(cfg: Config, message: str) -> None:
    status, data = telegram(cfg, "sendMessage", {
        "chat_id": cfg.telegram_chat,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })
    if not data.get("ok"):
        # nunca registra o token; a descrição do Telegram já explica o erro
        raise RuntimeError(f"Telegram recusou ({status}): {data.get('description', '')}")


# --------------------------------------------------------------------------
# Visibilidade do repositório (logs de repositório público são abertos a todos)
# --------------------------------------------------------------------------
def repo_publico() -> bool | None:
    """True = público, False = privado, None = não deu para saber."""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo:
        return None
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    token = os.environ.get("GITHUB_TOKEN", "")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.get(f"{api}/repos/{repo}", headers=headers, timeout=15)
        if resp.status_code == 200:
            return not resp.json().get("private", False)
        if resp.status_code == 404 and not token:
            return False  # sem login, repositório privado não aparece
    except requests.RequestException:
        pass
    return None


# --------------------------------------------------------------------------
# Diagnóstico: onde estão os e-mails do remetente?
# --------------------------------------------------------------------------
def header_summary(server: IMAPClient, uids: list[int]) -> list[str]:
    if not uids:
        return []
    out = []
    data = server.fetch(uids, ["BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)]", "FLAGS"])
    for uid in uids:
        raw = data[uid].get(b"BODY[HEADER.FIELDS (FROM SUBJECT DATE)]", b"")
        h = email.message_from_bytes(raw)
        lido = "lido" if b"\\Seen" in data[uid].get(b"FLAGS", ()) else "NÃO lido"
        out.append(f"    [{lido}] {h.get('Date', '')[:16]} | {decode(h.get('From'))} | {decode(h.get('Subject'))[:90]}")
    return out


def diagnose(cfg: Config) -> int:
    publico = repo_publico()
    detalhar = publico is False
    if not detalhar:
        log.warning("Repositório público ou visibilidade desconhecida: o diagnóstico mostra só "
                    "contagens, sem remetentes e assuntos (os logs ficariam visíveis a qualquer pessoa).")
    with IMAPClient(cfg.imap_host, port=cfg.imap_port, ssl=True, timeout=60) as server:
        server.login(cfg.email_user, cfg.email_password)
        folders = [f[2] for f in server.list_folders()]
        log.info("Pastas da caixa: %s", ", ".join(folders))
        for folder in folders:
            log.info("---- Pasta %s", folder)
            try:
                info = server.select_folder(folder, readonly=True)
                total = info.get(b"EXISTS", 0)
                log.info("  %d e-mails", total)
                dominios: set[int] = set()
                for end, nome in cfg.fontes:
                    dom = end.split("@", 1)[-1]
                    exato = server.search(["FROM", end]) if total else []
                    dominio = server.search(["FROM", dom]) if total else []
                    dominios.update(dominio)
                    log.info("  fonte %s: remetente '%s': %d | domínio %s: %d",
                             nome, end, len(exato), dom, len(dominio))
                if not detalhar:
                    continue
                for line in header_summary(server, sorted(dominios)[-10:]):
                    log.info(line)
                if folder.upper() == "INBOX" and total:
                    log.info("  Últimos 10 e-mails da INBOX:")
                    for line in header_summary(server, sorted(server.search(["ALL"]))[-10:]):
                        log.info(line)
            except Exception as exc:
                log.info("  Falha ao ler a pasta: %r", exc)
        log.info("Fim do diagnóstico.")
    return 0


# --------------------------------------------------------------------------
# Verificar configuração: confere tudo sem publicar nada
# --------------------------------------------------------------------------
class Relatorio:
    def __init__(self) -> None:
        self.linhas: list[str] = []
        self.faltas: list[str] = []

    def secao(self, titulo: str) -> None:
        self.linhas.append(f"\n### {titulo}")
        log.info("=== %s ===", titulo)

    def ok(self, texto: str) -> None:
        self.linhas.append(f"- ✅ {texto}")
        log.info("✅ %s", texto)

    def aviso(self, texto: str) -> None:
        self.linhas.append(f"- ⚠️ {texto}")
        log.warning("⚠️ %s", texto)

    def falta(self, texto: str) -> None:
        self.linhas.append(f"- ❌ {texto}")
        self.faltas.append(texto)
        log.error("❌ %s", texto)


def _testar_ia(r: Relatorio, nome: str, endpoint: str, key: str, model: str) -> bool:
    payload = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": 'Responda apenas o JSON {"ok": true}'}],
    }
    try:
        resp = requests.post(endpoint, json=payload, timeout=AI_TIMEOUT,
                             headers={"Authorization": f"Bearer {key}"})
    except requests.RequestException as exc:
        r.aviso(f"{nome} {model}: sem resposta ({exc.__class__.__name__}); tente de novo mais tarde")
        return False
    code = resp.status_code
    if code == 200:
        r.ok(f"{nome} {model}: respondeu")
        return True
    if code in (401, 403):
        r.falta(f"{nome} {model}: chave recusada ({code}); confira o secret {nome}_API_KEY")
    elif code == 404:
        r.falta(f"{nome} {model}: modelo não encontrado (404); confira a variável {nome}_MODEL "
                "na lista de modelos do provedor")
    elif code in TRANSIENT:
        r.aviso(f"{nome} {model}: limite ou sobrecarga momentânea ({code}); o bot tenta o próximo modelo")
    else:
        r.falta(f"{nome} {model}: respondeu {code}; confira {nome}_ENDPOINT e {nome}_MODEL")
    return False


def grupos_vistos(cfg: Config) -> dict[int, str]:
    """Grupos e canais que aparecem nas atualizações recentes do bot (só leitura).

    Quando o bot é adicionado a um grupo, o Telegram registra o evento por 24 h;
    assim o TI descobre o TELEGRAM_ID sem bot de terceiros. Não consome as
    atualizações (sem offset) e não publica nada.
    """
    _, data = telegram(cfg, "getUpdates", {"limit": 100})
    grupos: dict[int, str] = {}
    for upd in data.get("result", []) if data.get("ok") else []:
        for chave in ("my_chat_member", "message", "channel_post", "chat_member"):
            chat = (upd.get(chave) or {}).get("chat") or {}
            if chat.get("type") in ("group", "supergroup", "channel"):
                grupos[chat["id"]] = chat.get("title", "")
    return grupos


def verificar() -> int:
    r = Relatorio()
    cfg = Config(strict=False)

    r.secao("1. Variáveis e secrets")
    obrigatorias = [
        ("SERVER_IMAP", "Variable", cfg.imap_host),
        ("EMAIL_USER", "Variable", cfg.email_user),
        ("EMAIL_PASSWORD", "Secret", cfg.email_password),
        ("TELEGRAM_ID", "Variable", env("TELEGRAM_ID", "", required=False)),
        ("TELEGRAM_BOT_TOKEN", "Secret", env("TELEGRAM_BOT_TOKEN", "", required=False)),
    ]
    for nome, tipo, valor in obrigatorias:
        (r.ok if valor else r.falta)(f"{tipo} {nome}" + ("" if valor else ": não cadastrada"))
    cfg.telegram_token = env("TELEGRAM_BOT_TOKEN", "", required=False)
    cfg.telegram_chat = env("TELEGRAM_ID", "", required=False)

    if cfg.ai_key:
        r.ok("Secret AI_API_KEY (IA principal)")
    else:
        r.falta("Secret AI_API_KEY (IA principal): não cadastrado")
    if cfg.ai2_key:
        r.ok("Secret AI2_API_KEY (IA reserva)")
    else:
        r.aviso("Secret AI2_API_KEY (IA reserva) não cadastrado: sem reserva se a principal falhar")

    for end, nome in cfg.fontes:
        if endereco_valido(end):
            r.ok(f"Fonte {nome}: {end}")
        else:
            r.falta(f"Fonte {nome}: '{end}' não é um endereço completo; use o e-mail exato "
                    "(ex.: totvsinforma@totvs.com.br)")
    if any(end.lower() != DEFAULT_FROM for end, _ in cfg.fontes):
        r.aviso("Fontes além do TOTVS Informa: cadastre só comunicados públicos ou de massa. "
                "Nos planos gratuitos, a IA pode usar o conteúdo para treino; e-mails internos "
                "ou com dados de pessoas exigem provedor de IA que não use os dados")
    if cfg.test_filter:
        if endereco_valido(cfg.test_filter):
            r.aviso(f"TESTE_FROM_FILTER preenchido ({cfg.test_filter}): apague em produção")
        else:
            r.falta(f"TESTE_FROM_FILTER='{cfg.test_filter}' não é um endereço completo")
    if cfg.publico == DEFAULT_PUBLICO:
        r.aviso("PUBLICO não preenchida: usando o perfil genérico do público")
    else:
        r.ok(f"Público: {cfg.publico}")

    ativo = env("EFFINEWS_ATIVO", "", required=False).lower()
    if ativo == "true":
        r.ok("EFFINEWS_ATIVO=true: o agendamento está ligado")
    else:
        r.aviso("EFFINEWS_ATIVO diferente de true: o agendamento está desligado "
                "(ligue depois que tudo estiver ✅)")

    publico = repo_publico()
    if publico is True:
        r.falta("Repositório público: qualquer pessoa vê os logs. Torne-o privado "
                "(Settings > General > Danger Zone > Change visibility)")
    elif publico is False:
        r.ok("Repositório privado")
    else:
        r.aviso("Não foi possível conferir se o repositório é privado; confira em Settings")

    r.secao("2. Caixa de e-mail (IMAP)")
    if cfg.imap_host and cfg.email_user and cfg.email_password:
        try:
            with IMAPClient(cfg.imap_host, port=cfg.imap_port, ssl=True, timeout=60) as server:
                server.login(cfg.email_user, cfg.email_password)
                r.ok(f"Login em {cfg.imap_host}:{cfg.imap_port} com SSL")
                pastas = [f[2] for f in server.list_folders()]
                if cfg.imap_folder in pastas:
                    server.select_folder(cfg.imap_folder, readonly=True)  # só leitura
                    for end, nome in cfg.fontes:
                        nao_lidos = server.search(["UNSEEN", "FROM", end])
                        todos = server.search(["FROM", end])
                        if todos:
                            r.ok(f"Pasta {cfg.imap_folder}, fonte {nome}: {len(todos)} e-mail(s), "
                                 f"{len(nao_lidos)} não lido(s)")
                        else:
                            r.aviso(f"Fonte {nome}: nenhum e-mail de {end} ainda; confira a "
                                    "inscrição ou rode o EffiNews com diagnose")
                else:
                    r.falta(f"Pasta IMAP_FOLDER='{cfg.imap_folder}' não existe. Pastas: {', '.join(pastas)}")
                if cfg.processed_folder:
                    if cfg.processed_folder in pastas:
                        r.ok(f"Pasta de processados {cfg.processed_folder} existe")
                    else:
                        r.falta(f"Pasta IMAP_PROCESSED_FOLDER='{cfg.processed_folder}' não existe; "
                                "crie na caixa ou apague a variável")
        except Exception as exc:
            r.falta(f"IMAP: {exc.__class__.__name__}: {str(exc)[:200]} "
                    "(confira SERVER_IMAP, IMAP_PORT, EMAIL_USER e EMAIL_PASSWORD)")
    else:
        r.falta("IMAP não testado: faltam SERVER_IMAP, EMAIL_USER ou EMAIL_PASSWORD")

    r.secao("3. Inteligência artificial")
    algum = False
    for nome, endpoint, key, models in cfg.ai_providers():
        for model in models:
            algum = _testar_ia(r, nome, endpoint, key, model) or algum
    if cfg.ai_providers() and not algum:
        r.falta("Nenhum modelo de IA respondeu: os avisos sairiam sem resumo")

    r.secao("4. Telegram (nada é publicado)")
    if cfg.telegram_token:
        status, me = telegram(cfg, "getMe", {})
        if me.get("ok"):
            bot = me["result"]
            r.ok(f"Bot @{bot.get('username')} válido")
            grupos = grupos_vistos(cfg)
            if grupos:
                r.ok("Grupos em que o bot foi adicionado (últimas 24 h): "
                     + "; ".join(f"{t} → TELEGRAM_ID {i}" for i, t in grupos.items()))
            if not cfg.telegram_chat:
                r.aviso("Para descobrir o TELEGRAM_ID" + (
                    ": use o ID do grupo listado acima" if grupos else
                    ": adicione o bot ao grupo e rode esta verificação de novo para ver o ID"))
            if cfg.telegram_chat:
                status, chat = telegram(cfg, "getChat", {"chat_id": cfg.telegram_chat})
                if chat.get("ok"):
                    c = chat["result"]
                    r.ok(f"Grupo encontrado: {c.get('title') or c.get('id')} ({c.get('type')})")
                    status, mem = telegram(cfg, "getChatMember",
                                           {"chat_id": cfg.telegram_chat, "user_id": bot["id"]})
                    m = mem.get("result", {}) if mem.get("ok") else {}
                    st = m.get("status", "")
                    if st in ("administrator", "creator"):
                        r.ok("Bot é administrador do grupo")
                    elif st == "member" and c.get("type") != "channel":
                        r.ok("Bot é membro do grupo")
                    elif st == "restricted" and m.get("can_send_messages"):
                        r.ok("Bot pode enviar mensagens no grupo")
                    else:
                        r.falta(f"Bot sem permissão para enviar mensagens (situação: {st or 'desconhecida'}); "
                                "adicione-o ao grupo (em canal, como administrador)")
                else:
                    r.falta(f"Grupo não encontrado ({status}: {chat.get('description', '')}); confira "
                            "TELEGRAM_ID (grupo começa com -100) e se o bot foi adicionado")
        else:
            r.falta(f"TELEGRAM_BOT_TOKEN recusado ({status}); gere de novo no @BotFather")
    else:
        r.falta("Telegram não testado: falta TELEGRAM_BOT_TOKEN")

    if r.faltas:
        resumo = ["\n## ❌ O que falta", *[f"{i}. {t}" for i, t in enumerate(r.faltas, 1)]]
    else:
        resumo = ["\n## ✅ Tudo pronto", "Rode o EffiNews com dry_run e depois ligue o agendamento."]
    texto = "# Verificar configuração — EffiNews\n" + "\n".join(r.linhas + resumo) + "\n"
    log.info("\n".join(resumo))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(texto)
    return 1 if r.faltas else 0


# --------------------------------------------------------------------------
# Fluxo principal
# --------------------------------------------------------------------------
def search_senders(server: IMAPClient, criteria: list, cfg: Config) -> list[int]:
    """UIDs cujo remetente é idêntico ao de uma fonte.

    A busca FROM do IMAP compara por trecho (aceitaria, por exemplo,
    totvsinforma@totvs.com.br.golpe.com), por isso o endereço é conferido
    exatamente pelo cabeçalho antes de processar.
    """
    uids: set[int] = set()
    for sender in cfg.senders:
        uids.update(server.search(criteria + ["FROM", sender]))
    if not uids:
        return []
    data = server.fetch(sorted(uids), ["BODY.PEEK[HEADER.FIELDS (FROM)]"])
    ok = []
    for uid in sorted(uids):
        raw = data.get(uid, {}).get(b"BODY[HEADER.FIELDS (FROM)]", b"")
        sender = decode(email.message_from_bytes(raw).get("From"))
        if cfg.fonte_de(sender):
            ok.append(uid)
        else:
            log.warning("UID %s ignorado: remetente '%s' não é idêntico a nenhuma fonte.", uid, sender)
    return ok


def main() -> int:
    if env_bool("VERIFICAR"):
        return verificar()
    cfg = Config()
    if env_bool("DIAGNOSE"):
        return diagnose(cfg)
    log.info(
        "Conectando em %s:%s (pasta %s, remetentes %s, IA %s, dry_run=%s)",
        cfg.imap_host, cfg.imap_port, cfg.imap_folder, cfg.senders,
        " → ".join(",".join(m) for _, _, _, m in cfg.ai_providers()) or "desligada", cfg.dry_run,
    )

    failures = 0
    with IMAPClient(cfg.imap_host, port=cfg.imap_port, ssl=True, timeout=60) as server:
        server.login(cfg.email_user, cfg.email_password)
        server.select_folder(cfg.imap_folder, readonly=cfg.dry_run)

        if cfg.include_seen:
            uids = search_senders(server, [], cfg)
            log.info("TESTE com e-mails já lidos — total de %s: %d (processando os %d mais recentes)",
                     cfg.senders, len(uids), min(len(uids), cfg.max_emails))
            uids = uids[-cfg.max_emails:] if uids else []
        else:
            uids = search_senders(server, ["UNSEEN"], cfg)
            log.info("E-mails não lidos de %s: %d", cfg.senders, len(uids))
            uids = uids[: cfg.max_emails]

        # BODY.PEEK não marca como lido ao baixar
        fetched = server.fetch(uids, ["BODY.PEEK[]"]) if uids else {}
        for uid in uids:
            raw = fetched[uid][b"BODY[]"]
            msg = email.message_from_bytes(raw)
            subject = decode(msg.get("Subject")) or "(sem assunto)"
            sender = decode(msg.get("From"))
            try:
                date = parsedate_to_datetime(msg.get("Date")).strftime("%d/%m/%Y")
            except Exception:
                date = ""

            plain, rich = get_body(msg)
            if rich:
                text, links = html_to_text_and_links(rich)
            else:
                text, links = plain, []
            text = text or plain
            links = links[:MAX_LINKS_FOR_AI]

            log.info("UID %s | %s | %s | %d links", uid, sender, subject, len(links))
            fonte, is_test = cfg.fonte_de(sender) or (cfg.fontes[0][1], False)
            summary = ask_ai(cfg, subject, text, links, fonte) or fallback_summary(subject, text)
            message = build_message(summary, subject, date, links, test=is_test, fonte=fonte)

            if cfg.dry_run:
                log.info("DRY_RUN — mensagem que seria enviada:\n%s\n", message)
                continue

            try:
                send_telegram(cfg, message)
            except Exception as exc:
                failures += 1
                log.error("UID %s não enviado: %s", uid, exc)
                continue

            server.add_flags([uid], [b"\\Seen"])
            if cfg.processed_folder:
                try:
                    server.move([uid], cfg.processed_folder)
                except Exception as exc:
                    log.warning("Não moveu UID %s para %s: %s", uid, cfg.processed_folder, exc)
            log.info("UID %s enviado e marcado como lido.", uid)

    if failures:
        log.error("%d e-mail(s) com falha; serão tentados na próxima execução.", failures)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
