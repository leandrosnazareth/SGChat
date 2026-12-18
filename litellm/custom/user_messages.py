"""Mensagens ao usuário do AI Gateway (Task 5/6): catálogo em português + hooks de resposta.

1. Catálogo (litellm/policies/messages.yaml, recarregado sem reiniciar; texto padrão embutido):
   todo bloqueio ou falha que chega ao portal de chat vira uma frase clara, sem citar regras,
   termos detectados nem detalhes internos.
2. `error_detail(code, ...)`: detalhe das HTTPException dos hooks. O LiteLLM mostra ao cliente o
   valor de `detail["error"]` como `error.message`; por isso o TEXTO AMIGÁVEL vai em "error" e o
   código estável (SECURITY_POLICY_BLOCKED, MODEL_ACCESS_DENIED, TOKEN_QUOTA_EXCEEDED...) em "code"
   (também em `error.provider_specific_fields.code` na resposta HTTP).
3. Registrado como `custom.user_messages.handler` (último em `callbacks`):
   - `async_post_call_failure_hook`: troca falhas do provedor/IA Local por mensagem amigável;
   - (aviso de redirecionamento: ver o final do arquivo.)

ATENÇÃO — o texto das mensagens e dos avisos que viram parte da conversa (avisos de
redirecionamento) é reenviado ao modelo nos turnos seguintes e passa pelo Security Router.
Por isso NÃO pode conter endereços IP/URLs internas, nem palavras que as regras de segurança
tratam como não públicas (confidencial, sigiloso, restrito, senha/token seguidos de valor...).
tests/unit/test_user_messages.py garante que o catálogo inteiro é PUBLIC sob o security.yaml real.

Carregado pelo LiteLLM pelo caminho do arquivo, sem registro em sys.modules
(por isso sem `from __future__ import annotations`).
"""

import logging
import os
import threading

import yaml
from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger

POLICY_PATH = os.environ.get("MESSAGES_POLICY_PATH", "/app/policies/messages.yaml")
LOCAL_MODELS = frozenset(m.strip() for m in os.environ.get("LOCAL_MODELS", "local-ai,auto").split(",") if m.strip())

logger = logging.getLogger("corporate.user_messages")

# Texto padrão: usado se messages.yaml faltar ou estiver inválido, e para chaves que ele não define.
# Chave = CÓDIGO ou CÓDIGO.motivo (o texto mais específico vence).
DEFAULT_MESSAGES = {
    # --- bloqueios e negações (HTTP 403/429) ---
    "SECURITY_POLICY_BLOCKED":
        "Sua mensagem parece conter uma senha ou chave de acesso e não foi enviada a nenhum modelo. "
        "Retire a informação sensível do texto e tente de novo.",
    "MODEL_ACCESS_DENIED":
        "Você não tem acesso ao modelo solicitado. Escolha outro modelo na lista ou peça acesso ao administrador.",
    "MODEL_ACCESS_DENIED.model_not_allowed":
        "O modelo {model} não está liberado para o seu perfil. Escolha outro modelo na lista ou peça acesso ao administrador.",
    "MODEL_ACCESS_DENIED.missing_identity":
        "Não foi possível identificar o seu usuário. Entre de novo no portal; se o problema continuar, procure o administrador.",
    "MODEL_ACCESS_DENIED.policy_unavailable":
        "O controle de acesso aos modelos está temporariamente indisponível. Tente de novo em alguns minutos ou procure o administrador.",
    "MODEL_ACCESS_DENIED.auto_no_candidate":
        "Nenhum modelo liberado para o seu perfil está disponível agora para este pedido. "
        "Tente de novo em instantes ou escolha um modelo específico.",
    "TOKEN_QUOTA_EXCEEDED":
        "Você usou toda a sua cota de tokens do modelo {model} neste período, e o administrador configurou o bloqueio. "
        "A cota volta no início do próximo período. Acompanhe o consumo na página Meu consumo.",
    "BUDGET_EXCEEDED":
        "O limite de custo do modelo {model} foi atingido neste período, e o administrador configurou o bloqueio. "
        "Aguarde o próximo período ou procure o administrador.",
    "QUOTA_CHECK_UNAVAILABLE":
        "Não foi possível conferir a sua cota agora. Tente de novo em alguns minutos.",
    # --- falhas (HTTP 429/5xx) ---
    "RATE_LIMITED":
        "Muitas requisições em pouco tempo. Aguarde um instante e tente de novo.",
    "LOCAL_AI_UNAVAILABLE":
        "A IA Local está indisponível no momento. Tente de novo em alguns minutos; se continuar, avise o administrador.",
    "PROVIDER_UNAVAILABLE":
        "O modelo {model} está indisponível ou atingiu o limite do provedor. "
        "Tente de novo em alguns minutos ou escolha outro modelo.",
    "SERVICE_ERROR":
        "Não foi possível concluir o pedido. Tente de novo; se o erro continuar, informe ao administrador o horário da tentativa.",
    # --- avisos no início da resposta, quando ela veio da IA Local no lugar do modelo escolhido ---
    "NOTICE.SECURITY_POLICY":
        "ℹ️ Esta resposta foi gerada pela IA Local, e não pelo modelo {model}: o conteúdo da sua mensagem "
        "não pode ser enviado a serviços externos. Os dados permanecem na empresa.",
    "NOTICE.TOKEN_QUOTA_EXCEEDED":
        "ℹ️ Esta resposta foi gerada pela IA Local: a sua cota de tokens do modelo {model} neste período foi atingida. "
        "Acompanhe o consumo na página Meu consumo.",
    "NOTICE.BUDGET_EXCEEDED":
        "ℹ️ Esta resposta foi gerada pela IA Local: o limite de custo do modelo {model} neste período foi atingido.",
    "NOTICE.QUOTA_CHECK_UNAVAILABLE":
        "ℹ️ Esta resposta foi gerada pela IA Local: não foi possível conferir a sua cota do modelo {model} agora.",
}
KNOWN_KEYS = frozenset(DEFAULT_MESSAGES)
BASE_CODES = frozenset(k.split(".", 1)[0] for k in DEFAULT_MESSAGES)


class MessagesError(ValueError):
    """messages.yaml estruturalmente inválido."""


class _Safe(dict):
    """format_map que mantém {chave} quando falta o valor (nunca levanta KeyError)."""

    def __missing__(self, key):
        return "{" + key + "}"


class Catalog:
    def __init__(self, texts: dict, notices_enabled: bool = True):
        self.texts, self.notices_enabled = texts, notices_enabled

    def text(self, key: str, reason: str | None = None, **ctx) -> str:
        template = (self.texts.get(f"{key}.{reason}") if reason else None) or self.texts.get(key) or DEFAULT_MESSAGES.get(key)
        if template is None:
            template = self.texts.get("SERVICE_ERROR") or DEFAULT_MESSAGES["SERVICE_ERROR"]
        try:
            return template.format_map(_Safe({k: ("" if v is None else v) for k, v in ctx.items()}))
        except (ValueError, IndexError, AttributeError):
            return template


def parse_messages(raw: object) -> Catalog:
    if not isinstance(raw, dict):
        raise MessagesError("a política de mensagens deve ser um mapeamento YAML")
    if raw.get("version") != 1:
        raise MessagesError(f"versão não suportada: {raw.get('version')!r}")
    messages = raw.get("messages") or {}
    if not isinstance(messages, dict):
        raise MessagesError("'messages' deve ser um mapeamento código → texto")
    texts = dict(DEFAULT_MESSAGES)
    for key, value in messages.items():
        if not isinstance(key, str) or key.split(".", 1)[0] not in BASE_CODES:
            raise MessagesError(f"código de mensagem desconhecido: {key!r} (use um de {sorted(BASE_CODES)})")
        if not isinstance(value, str) or not value.strip():
            raise MessagesError(f"mensagem {key!r}: o texto deve ser uma frase não vazia")
        texts[key] = value.strip()
    notices = raw.get("notices", {})
    if not isinstance(notices, dict) or not isinstance(notices.get("enabled", True), bool):
        raise MessagesError("'notices.enabled' deve ser true ou false")
    return Catalog(texts, notices.get("enabled", True))


class CatalogStore:
    """Carrega messages.yaml e recarrega quando ele muda. Nunca levanta: erro → texto padrão."""

    def __init__(self, path: str):
        self.path = path
        self._signature = None
        self._catalog = Catalog(dict(DEFAULT_MESSAGES))
        self._error = None
        self._lock = threading.Lock()

    def get(self) -> Catalog:
        try:
            st = os.stat(self.path)
            signature = (st.st_mtime, st.st_size)
        except OSError:
            self._fail(None, "arquivo de mensagens ausente")
            return self._catalog
        if signature != self._signature:
            with self._lock:
                if signature != self._signature:
                    try:
                        with open(self.path, encoding="utf-8") as fh:
                            catalog = parse_messages(yaml.safe_load(fh))
                    except (OSError, yaml.YAMLError, MessagesError) as err:
                        self._signature = signature
                        self._fail(signature, f"{self.path} inválido: {err}")
                        return self._catalog
                    self._signature, self._catalog, self._error = signature, catalog, None
        return self._catalog

    def _fail(self, signature, message: str) -> None:
        if message != self._error:
            logger.error("user_messages: %s — usando as mensagens padrão", message)
        self._catalog, self._error = Catalog(dict(DEFAULT_MESSAGES)), message
        if signature is None:
            self._signature = None


STORE = CatalogStore(POLICY_PATH)


def friendly(code: str, reason: str | None = None, **ctx) -> str:
    """Texto amigável do código (e motivo opcional); nunca levanta."""
    try:
        return STORE.get().text(code, reason, **ctx)
    except Exception:  # catálogo nunca pode derrubar uma resposta de erro
        return DEFAULT_MESSAGES.get(code) or DEFAULT_MESSAGES["SERVICE_ERROR"]


def error_detail(code: str, **fields) -> dict:
    """Detalhe de HTTPException: {"error": texto amigável, "code": código, **campos}."""
    reason = fields.get("reason")
    ctx = {k: v for k, v in fields.items() if k != "reason" and (isinstance(v, (str, int, float)) or v is None)}
    return {"error": friendly(code, reason, **ctx), "code": code, **{k: v for k, v in fields.items() if v is not None}}


def notices_enabled() -> bool:
    try:
        return STORE.get().notices_enabled
    except Exception:
        return True


# --- hook de falhas ----------------------------------------------------------------------------

def _status_of(exc: Exception):
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def translate_failure(request_data: dict, exc: Exception):
    """HTTPException amigável para falhas do provedor/IA Local; None = deixar o erro original."""
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict) and detail.get("code") in BASE_CODES:
            return None                                          # já é uma mensagem nossa
        if exc.status_code == 429:                               # limite de requisições do próprio gateway
            return HTTPException(status_code=429, detail=error_detail("RATE_LIMITED"))
        return None
    model = (request_data or {}).get("model") or "solicitado"
    name = type(exc).__name__
    text = f"{name} {exc}".lower()
    status = _status_of(exc)
    if name in ("RateLimitError",) or status == 429:
        if model in LOCAL_MODELS:
            return HTTPException(status_code=503, detail=error_detail("LOCAL_AI_UNAVAILABLE", model=model))
        return HTTPException(status_code=429, detail=error_detail("PROVIDER_UNAVAILABLE", model=model))
    transient = name in ("APIConnectionError", "Timeout", "APITimeoutError", "ServiceUnavailableError",
                         "InternalServerError", "BadGatewayError", "APIError") \
        or (status is not None and status >= 500) \
        or any(s in text for s in ("connection refused", "connecterror", "timed out", "name or service not known",
                                   "no route to host", "all connection attempts failed"))
    if transient:
        code = "LOCAL_AI_UNAVAILABLE" if model in LOCAL_MODELS else "PROVIDER_UNAVAILABLE"
        return HTTPException(status_code=503, detail=error_detail(code, model=model))
    return None


# --- aviso de redirecionamento ------------------------------------------------------------------------
# Quando o usuário escolheu um modelo externo e a política trocou pela IA Local (conteúdo não público ou
# cota esgotada), a resposta começa com um aviso curto. O motivo vem de metadata.spend_logs_metadata,
# que os hooks de segurança e de cota preencheram na requisição.

NOTICE_KEYS = {
    "SECURITY_POLICY": "NOTICE.SECURITY_POLICY",
    "TOKEN_QUOTA_EXCEEDED": "NOTICE.TOKEN_QUOTA_EXCEEDED",
    "BUDGET_EXCEEDED": "NOTICE.BUDGET_EXCEEDED",
    "QUOTA_CHECK_UNAVAILABLE": "NOTICE.QUOTA_CHECK_UNAVAILABLE",
}
NOTICE_SEPARATOR = "\n\n"


def notice_text(request_data) -> str | None:
    """Aviso a inserir na resposta, ou None quando não houve redirecionamento que o usuário precise saber."""
    try:
        meta = ((request_data or {}).get("metadata") or {}).get("spend_logs_metadata") or {}
        requested, effective, reason = meta.get("requested_model"), meta.get("effective_model"), meta.get("routing_reason")
        key = NOTICE_KEYS.get(reason)
        if (key is None or meta.get("blocked") or not requested or not effective or requested == effective
                or requested == "auto" or requested in LOCAL_MODELS or effective not in LOCAL_MODELS):
            return None
        if not notices_enabled():
            return None
        return friendly(key, model=requested)
    except Exception:
        return None


def _prefixed_response(response, notice: str):
    """Cópia da resposta (sem streaming) com o aviso antes do texto; None se não houver texto.
    Copia, não altera o original: o registro no Langfuse usa o objeto original e não deve conter o aviso."""
    choices = getattr(response, "choices", None)
    content = getattr(getattr(choices[0], "message", None), "content", None) if choices else None
    if not isinstance(content, str) or not content:
        return None
    clone = response.model_copy(deep=True)
    clone.choices[0].message.content = notice + NOTICE_SEPARATOR + content
    return clone


def _prefixed_chunk(chunk, notice: str):
    """Cópia do pedaço de streaming com o aviso antes do texto; None se o pedaço não tem texto."""
    choices = getattr(chunk, "choices", None)
    content = getattr(getattr(choices[0], "delta", None), "content", None) if choices else None
    if not isinstance(content, str) or not content:
        return None
    clone = chunk.model_copy(deep=True)
    clone.choices[0].delta.content = notice + NOTICE_SEPARATOR + content
    return clone


class UserMessages(CustomLogger):
    async def async_post_call_failure_hook(self, request_data, original_exception, user_api_key_dict, traceback_str=None):
        try:
            replacement = translate_failure(request_data, original_exception)
        except Exception as err:   # o tradutor nunca pode piorar o erro original
            logger.error("user_messages: falha ao traduzir o erro (%s)", type(err).__name__)
            return None
        if replacement is not None:
            logger.warning("user_messages: erro %s → %s (modelo %s)", type(original_exception).__name__,
                           replacement.detail.get("code"), (request_data or {}).get("model"))
        return replacement

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        notice = notice_text(data)
        if notice is None:
            return None
        try:
            return _prefixed_response(response, notice)
        except Exception as err:   # nunca perder a resposta por causa do aviso
            logger.error("user_messages: falha ao inserir o aviso (%s)", type(err).__name__)
            return None

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
        notice = notice_text(request_data)
        pending = notice is not None
        async for chunk in response:
            if pending:
                try:
                    changed = _prefixed_chunk(chunk, notice)
                except Exception as err:
                    logger.error("user_messages: falha ao inserir o aviso no streaming (%s)", type(err).__name__)
                    changed, pending = None, False
                if changed is not None:
                    chunk, pending = changed, False      # só o primeiro pedaço com texto recebe o aviso
            yield chunk


handler = UserMessages()
