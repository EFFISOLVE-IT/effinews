# EffiNews — GitHub Action

Lê os comunicados que chegam numa caixa de e-mail, resume cada um com IA no estilo Telegram e publica no grupo da equipe. A fonte padrão é a newsletter do **TOTVS Informa**, e outras fontes podem ser cadastradas. Produto da [EFFISOLVE](https://effisolve.com.br).

> **Para implantar numa empresa, não use este repositório diretamente:** crie o seu a partir do modelo [EFFISOLVE-IT/effinews-modelo](https://github.com/EFFISOLVE-IT/effinews-modelo) e siga o passo a passo do README de lá.

## O que a mensagem traz

- título com emoji, o nome da fonte e a data do e-mail;
- até 5 tópicos curtos, cada um com emoji e o link **👉 Leia mais** do próprio e-mail;
- a linha **⚠️ Ação** só quando o e-mail pede uma ação ou cita um prazo;
- no fim, a assinatura discreta *🤖 EffiNews · EFFISOLVE*.

A IA só escolhe qual link vai em cada tópico: os links são sempre os do e-mail. Rodapé, redes sociais e descadastro são descartados. O prompt proíbe inventar datas, prazos ou números (temperatura 0.1).

## Fontes

Cada fonte é um remetente, identificado pelo **endereço exato**, mais o nome que aparece no aviso. Uma por linha, na variável `FONTES`:

```
totvsinforma@totvs.com.br | TOTVS Informa
boletim@fornecedor.com.br | Boletim do Fornecedor
```

- Sem `FONTES`, vale só o TOTVS Informa (ou o remetente de `TOTVS_FROM_FILTER`, por compatibilidade).
- Filtrar só por uma palavra deixaria passar phishing. Por isso a Action recusa fonte que não seja um endereço completo.
- Cadastre só comunicados públicos ou de massa (newsletters, boletins). Veja Privacidade.

## Como funciona

1. Busca por IMAP com SSL os e-mails **não lidos** das fontes.
2. Resume com a IA principal (padrão: Groq, `openai/gpt-oss-120b` e `openai/gpt-oss-20b`). Se ela falhar, usa a reserva (padrão: Google Gemini, `gemini-flash-latest` e `gemini-flash-lite-latest`). Cada modelo tem até 3 tentativas.
3. Modelo que falha por sobrecarga, limite ou demora fica **pausado** por `ai_pausa_min` minutos (padrão 120). O estado fica no cache do Actions (`effinews-ia-*`).
4. Se todas as IAs falharem, o aviso sai mesmo assim, com trechos do e-mail.
5. Só depois que o Telegram confirma o envio o e-mail é marcado como lido (e movido, se `imap_processed_folder` estiver preenchida). Se o envio falhar, ele é tentado de novo na próxima execução.

Qualquer provedor com API no padrão OpenAI (`chat/completions`) funciona: troque `ai_endpoint`, `ai_model` e `ai_api_key`, sem mexer no código.

## Uso

```yaml
- uses: EFFISOLVE-IT/effinews@v1
  with:
    server_imap: ${{ vars.SERVER_IMAP }}
    email_user: ${{ vars.EMAIL_USER }}
    email_password: ${{ secrets.EMAIL_PASSWORD }}
    telegram_id: ${{ vars.TELEGRAM_ID }}
    telegram_bot_token: ${{ secrets.TELEGRAM_BOT_TOKEN }}
    ai_api_key: ${{ secrets.AI_API_KEY }}
    ai2_api_key: ${{ secrets.AI2_API_KEY }}
```

O workflow completo, com agendamento, testes e a verificação de configuração, está no modelo.

## Entradas

Toda entrada também pode vir de uma variável de ambiente com o nome entre parênteses; `with:` tem prioridade.

| Entrada (variável) | Padrão | Para que serve |
|---|---|---|
| `server_imap` (`SERVER_IMAP`) | — obrigatória | servidor IMAP |
| `imap_port` (`IMAP_PORT`) | `993` | porta IMAP com SSL |
| `email_user` (`EMAIL_USER`) | — obrigatória | endereço da caixa |
| `email_password` (`EMAIL_PASSWORD`) | — obrigatória | senha da caixa (secret) |
| `imap_folder` (`IMAP_FOLDER`) | `INBOX` | pasta lida |
| `imap_processed_folder` (`IMAP_PROCESSED_FOLDER`) | vazio | pasta para onde mover depois de publicar (precisa existir) |
| `fontes` (`FONTES`) | `totvsinforma@totvs.com.br \| TOTVS Informa` | fontes, uma por linha: `endereço exato \| nome no aviso` |
| `totvs_from_filter` (`TOTVS_FROM_FILTER`) | vazio | compatibilidade: remetente único, usado quando `fontes` está vazia |
| `teste_from_filter` (`TESTE_FROM_FILTER`) | vazio | remetente extra para testes; o aviso sai com 🧪 TESTE |
| `telegram_bot_token` (`TELEGRAM_BOT_TOKEN`) | — obrigatória | token do bot (secret) |
| `telegram_id` (`TELEGRAM_ID`) | — obrigatória | ID do grupo (começa com `-100`) |
| `publico` (`PUBLICO`) | a equipe de TI e sistemas da empresa | para quem são os avisos; entra no prompt da IA |
| `ai_endpoint` (`AI_ENDPOINT`) | Groq | endpoint da IA principal |
| `ai_model` (`AI_MODEL`) | `openai/gpt-oss-120b,openai/gpt-oss-20b` | modelos da IA principal, em ordem |
| `ai_api_key` (`AI_API_KEY`) | vazio | chave da IA principal (secret) |
| `ai2_endpoint` (`AI2_ENDPOINT`) | Gemini (compatível com OpenAI) | endpoint da IA reserva |
| `ai2_model` (`AI2_MODEL`) | `gemini-flash-latest,gemini-flash-lite-latest` | modelos da IA reserva |
| `ai2_api_key` (`AI2_API_KEY`) | vazio | chave da IA reserva (secret); sem ela, sem reserva |
| `ai_ordem` (`AI_ORDEM`) | `AI,AI2` | `AI2,AI` tenta a reserva primeiro |
| `ai_pausa_min` (`AI_PAUSA_MIN`) | `120` | minutos de pausa de um modelo que falhou; `0` desliga |
| `dry_run` | `false` | só mostra no log; não envia nem marca como lido |
| `include_seen` | `false` | inclui e-mails já lidos (só com `dry_run`) |
| `diagnose` | `false` | lista as pastas e onde estão os e-mails das fontes |
| `max_emails` | `10` | máximo de e-mails por execução |
| `verificar` | `false` | confere a configuração e testa IMAP, IA e Telegram sem publicar nada |

## Versões

- `@v1` recebe correções e melhorias compatíveis. É o recomendado.
- `@v1.0.0` (e as próximas `v1.x.y`) ficam fixas, para quem prefere atualizar só quando decidir.
- Uma mudança incompatível vira `v2`; a `v1` continua funcionando.

## Privacidade

- O conteúdo enviado à IA é só o texto do comunicado, com os endereços de e-mail trocados por `[e-mail]`.
- Nos planos gratuitos, os provedores de IA podem usar o conteúdo enviado para melhorar seus produtos. Por isso as fontes devem ser só comunicados públicos ou de massa. E-mails internos ou com dados de pessoas exigem um provedor de IA que não use os dados para treino.
- Use um repositório **privado**: em repositório público os logs ficam visíveis a qualquer pessoa. O diagnóstico omite remetentes e assuntos quando não confirma que o repositório é privado.

## Licença

Todos os direitos reservados. Uso permitido apenas como GitHub Action, por `uses: EFFISOLVE-IT/effinews@v1`. Veja [LICENSE](LICENSE).

TOTVS, Protheus e TOTVS Informa são marcas de seus respectivos titulares. O EffiNews é independente e não é afiliado à TOTVS S.A.
