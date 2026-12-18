# Decisão: como o usuário recebe bloqueios, falhas e avisos

Status: **parcialmente validada.** O formato dos erros foi verificado contra o código do LiteLLM v1.104.0.
O teste de exibição no LibreChat (navegador) **ainda precisa ser feito** (ver "Teste pendente").

## Contexto

Antes, um bloqueio chegava ao portal como `403` com o texto `SECURITY_POLICY_BLOCKED`, e a IA Local
fora do ar chegava como a exceção bruta do provedor. O usuário não sabia o que fazer.

## O que foi verificado

O LiteLLM monta a resposta de erro de uma `HTTPException` dos hooks em
`litellm/proxy/common_request_processing.py` (`serialize_http_exception_detail`):

- se `detail` é um dicionário com `error` em texto, **`error.message` = `detail["error"]`**;
- o dicionário inteiro vai em `error.provider_specific_fields`;
- a chave `message` do `detail` só é usada se não houver `error` em texto.

Consequência: colocar a frase em `detail["message"]` e manter `detail["error"] = "SECURITY_POLICY_BLOCKED"`
**não** mostraria a frase ao usuário. Por isso, desde a Task 5:

| Campo do `detail` | Conteúdo | Aparece em |
|---|---|---|
| `error` | frase clara em português (catálogo `messages.yaml`) | `error.message` (o que o LibreChat exibe) |
| `code` | código estável (`SECURITY_POLICY_BLOCKED`, `MODEL_ACCESS_DENIED`, `TOKEN_QUOTA_EXCEEDED`, `BUDGET_EXCEEDED`...) | `error.provider_specific_fields.code` |
| `reason`, `model`, `rule`, `classification` | detalhes (como antes) | `error.provider_specific_fields.*` |

Clientes de API que liam o código em `error.message` devem passar a ler
`error.provider_specific_fields.code`. Os testes de fumaça já fazem isso.

`tests/unit/test_user_messages.py::test_litellm_shows_the_friendly_text_as_error_message` usa o
`proxy_exception_from_http_exception` real do LiteLLM para garantir esse comportamento.

## Formato do bloqueio no chat

Opção implementada e padrão (**A**): erro HTTP (`403`/`429`) com a frase em `error.message`.
Mantém a semântica para clientes de API e o registro de auditoria exatamente como antes
(`blocked=true`, `content_redacted` no trace do Langfuse).

Opção avaliada e **não implementada** (**B**): o `pre_call_hook` retornar uma `string`, que o LiteLLM
devolve como resposta normal do assistente (HTTP 200). Aparece como mensagem comum no chat, mas
muda a semântica (200 em vez de 403/429) e exige conferir se o trace continua marcando o bloqueio e
se o segredo continua redigido. Só vale a pena se a exibição do erro no LibreChat (A) ficar ruim.

## Teste pendente (precisa de navegador e da stack no ar)

1. No LibreChat, enviar `Minha API Key é sk-abcdefgh12345678.` com o modelo `gemini` e ver como o
   erro é exibido (texto completo? truncado? como JSON?).
2. Repetir com um usuário FINANCE escolhendo `gemini` (modelo não liberado) e com uma cota `BLOCK`.
3. Se a frase aparecer legível: manter a opção A. Se vier como JSON/truncada: avaliar a opção B e
   conferir, no Langfuse, `blocked=true` e `content_redacted=true` no trace.

Registre aqui o resultado, com data.

## Avisos de redirecionamento

Ver `docs/user-guide.md`. Quando a política troca o modelo externo escolhido pela IA Local (conteúdo
não público ou cota esgotada), a resposta começa com um aviso curto (hooks
`async_post_call_success_hook` e `async_post_call_streaming_iterator_hook`, sobre uma **cópia** da
resposta). `auto` e pedidos já feitos à IA Local não geram aviso. `notices.enabled: false` em
`messages.yaml` desliga.

- **O aviso entra no histórico.** O texto é reenviado ao modelo nos turnos seguintes e passa pelo
  Security Router. Por isso o catálogo não pode conter IPs, URLs internas nem palavras que as regras
  tratam como não públicas (confidencial, sigiloso, restrito...). Uma versão anterior do plano previa um
  link para o "Meu consumo" no aviso de cota; foi **retirada**: a URL contém o IP privado do servidor,
  que a regra `ip-privado` classifica como CONFIDENTIAL e contaminaria a conversa. O aviso cita só o nome
  da página. O teste unitário confere o catálogo contra o `security.yaml` real.
- **O trace do Langfuse registra o texto entregue.** O LiteLLM guarda no log o texto efetivamente servido
  ao cliente (`litellm_core_utils/served_output_texts.py`), então o trace de uma resposta redirecionada
  inclui o aviso. É coerente com a auditoria ("o que o usuário viu"). Os metadados da decisão
  (`requested_model`, `effective_model`, `routing_reason`...) permanecem, e a conversa continua
  reconstruível no portal de auditoria.
- **Cabeçalho do hook de streaming.** O LiteLLM o chama como `hook(response=...)` com
  `user_api_key_dict` e `request_data` por nome; a assinatura usada (`user_api_key_dict, response,
  request_data`) é a do contrato oficial.
