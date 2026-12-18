"""Testes unitários das mensagens ao usuário (litellm/custom/user_messages.py).

Executados dentro do container do gateway, sem pytest:

    tests/run-unit.sh user_messages

O catálogo inteiro (erros e avisos) precisa ser classificado como PUBLIC pelo security.yaml REAL:
os avisos viram parte da conversa e são reenviados ao modelo nos turnos seguintes.
"""

import asyncio
import importlib.util
import logging
import os
import re
import sys
import tempfile
import time
import traceback

import httpx
import litellm
import yaml

logging.disable(logging.CRITICAL)
os.environ["SECURITY_POLICY_PATH"] = "/nao/existe.yaml"
os.environ["MODEL_ACCESS_POLICY_PATH"] = "/nao/existe.yaml"
os.environ["QUOTA_POLICY_PATH"] = "/nao/existe.yaml"
os.environ["LOCAL_AI_URL"] = "http://gpu.corp.local:11434"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


um = load("custom.user_messages", "/app/custom/user_messages.py")
sr = load("custom.security_router", "/app/custom/security_router.py")
ma = load("custom.model_access", "/app/custom/model_access.py")
SECURITY = sr.parse_security(yaml.safe_load(open("/app/policies/security.yaml").read()))


def write(text):
    fd, path = tempfile.mkstemp(suffix=".yaml")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    return path


def run(coro):
    return asyncio.run(coro)


# --- o catálogo é público (não reclassifica a conversa) ------------------------------------------

CONTEXTS = [{"model": "gemini"}, {"model": "gemini", "reason": "model_not_allowed"}, {}]


def all_texts(catalog):
    for key in sorted(catalog.texts):
        for ctx in CONTEXTS:
            yield key, catalog.text(key, **ctx)


def test_default_catalog_is_public_under_real_security_policy():
    catalog = um.Catalog(dict(um.DEFAULT_MESSAGES))
    for key, text in all_texts(catalog):
        findings = sr.local_findings(SECURITY, text)
        assert not findings, f"{key}: {text!r} → {[(f.classification, f.reason) for f in findings]}"
        assert sr.consolidate(findings)[0] == "PUBLIC"


def test_shipped_messages_yaml_is_public_and_valid():
    catalog = um.parse_messages(yaml.safe_load(open("/app/policies/messages.yaml").read()))
    for key, text in all_texts(catalog):
        assert not sr.local_findings(SECURITY, text), f"{key}: {text!r}"


def test_catalog_has_no_ips_urls_or_emails():
    for key, text in all_texts(um.Catalog(dict(um.DEFAULT_MESSAGES))):
        assert not re.search(r"https?://|\d+\.\d+\.\d+\.\d+|@\w+\.\w+|www\.", text), f"{key}: {text!r}"


def test_a_leaky_message_would_be_caught_by_the_check():
    # Controle do próprio teste: texto com IP privado ou palavra-chave seria reclassificado.
    for bad in ("Veja em https://192.168.1.20:3095", "Conteúdo confidencial redirecionado", "acesse intranet.empresa.com.br"):
        assert sr.local_findings(SECURITY, bad), bad


def test_every_message_is_a_sentence_for_the_user():
    catalog = um.Catalog(dict(um.DEFAULT_MESSAGES))
    for key in sorted(catalog.texts):
        text = catalog.text(key, model="gemini")
        assert len(text) > 25 and (text[0].isupper() or text.startswith("ℹ️")) and text.rstrip().endswith("."), f"{key}: {text!r}"
        assert not re.search(r"\b(regex|classifier|CONFIDENTIAL|RESTRICTED|traceback|exception)\b", text, re.I), f"{key}: {text!r}"
        assert "{" not in text, f"{key}: placeholder sem valor: {text!r}"


# --- carga e validação -------------------------------------------------------------------------------

def test_parse_messages_overrides_and_validation():
    cat = um.parse_messages(yaml.safe_load('version: 1\nmessages:\n  RATE_LIMITED: "Calma lá."\n  MODEL_ACCESS_DENIED.missing_identity: "Entre de novo."'))
    assert cat.text("RATE_LIMITED") == "Calma lá." and cat.text("MODEL_ACCESS_DENIED", "missing_identity") == "Entre de novo."
    assert cat.text("SECURITY_POLICY_BLOCKED") == um.DEFAULT_MESSAGES["SECURITY_POLICY_BLOCKED"]   # o que não foi dado continua padrão
    for bad in ("version: 2", "[]", "version: 1\nmessages: [a]", "version: 1\nmessages:\n  CODIGO_INEXISTENTE: x",
                "version: 1\nmessages:\n  RATE_LIMITED: ''", "version: 1\nmessages:\n  RATE_LIMITED: 5",
                "version: 1\nnotices: {enabled: talvez}", "version: 1\nnotices: sim"):
        try:
            um.parse_messages(yaml.safe_load(bad))
        except um.MessagesError:
            continue
        raise AssertionError(f"aceitou: {bad}")


def test_notices_flag():
    assert um.parse_messages(yaml.safe_load("version: 1")).notices_enabled is True
    assert um.parse_messages(yaml.safe_load("version: 1\nnotices: {enabled: false}")).notices_enabled is False


def test_text_specific_reason_beats_generic_and_placeholders_are_safe():
    cat = um.Catalog(dict(um.DEFAULT_MESSAGES))
    assert "gemini" in cat.text("MODEL_ACCESS_DENIED", "model_not_allowed", model="gemini")
    assert cat.text("MODEL_ACCESS_DENIED", "motivo_desconhecido") == um.DEFAULT_MESSAGES["MODEL_ACCESS_DENIED"]
    assert "{model}" in cat.text("TOKEN_QUOTA_EXCEEDED")                  # faltou o valor: mantém o placeholder, não levanta
    assert cat.text("CODIGO_NOVO") == um.DEFAULT_MESSAGES["SERVICE_ERROR"]
    assert um.Catalog({"X": "chave {a.b} quebrada {"}).text("X") == "chave {a.b} quebrada {"   # formato inválido não levanta


def test_store_missing_or_invalid_file_falls_back_to_defaults():
    assert um.CatalogStore("/nao/existe.yaml").get().text("RATE_LIMITED") == um.DEFAULT_MESSAGES["RATE_LIMITED"]
    path = write("version: 1\nmessages: [quebrado")
    store = um.CatalogStore(path)
    assert store.get().text("RATE_LIMITED") == um.DEFAULT_MESSAGES["RATE_LIMITED"]       # não levanta


def test_store_hot_reload():
    path = write('version: 1\nmessages:\n  RATE_LIMITED: "Primeira."')
    store = um.CatalogStore(path)
    assert store.get().text("RATE_LIMITED") == "Primeira."
    time.sleep(0.01)
    with open(path, "w") as fh:
        fh.write('version: 1\nmessages:\n  RATE_LIMITED: "Segunda, com mais texto."')
    assert store.get().text("RATE_LIMITED") == "Segunda, com mais texto."
    with open(path, "w") as fh:
        fh.write("version: 9")                                                          # ficou inválido: volta ao padrão
    assert store.get().text("RATE_LIMITED") == um.DEFAULT_MESSAGES["RATE_LIMITED"]


# --- detalhe do erro HTTP ---------------------------------------------------------------------------

def test_error_detail_puts_friendly_text_in_error_and_code_in_code():
    d = um.error_detail("MODEL_ACCESS_DENIED", reason="model_not_allowed", model="gemini")
    assert d["code"] == "MODEL_ACCESS_DENIED" and d["reason"] == "model_not_allowed" and d["model"] == "gemini"
    assert d["error"] != "MODEL_ACCESS_DENIED" and "gemini" in d["error"] and d["error"].endswith(".")
    d = um.error_detail("TOKEN_QUOTA_EXCEEDED", rule=None, model="gemini")
    assert "rule" not in d and d["code"] == "TOKEN_QUOTA_EXCEEDED"


def test_litellm_shows_the_friendly_text_as_error_message():
    # O LiteLLM usa detail["error"] como error.message e guarda o resto em provider_specific_fields.
    from litellm.proxy.common_request_processing import proxy_exception_from_http_exception
    exc = um.HTTPException(status_code=403, detail=um.error_detail("SECURITY_POLICY_BLOCKED", classification="RESTRICTED"))
    pe = proxy_exception_from_http_exception(exc, {})
    assert pe.message == um.DEFAULT_MESSAGES["SECURITY_POLICY_BLOCKED"]
    assert pe.provider_specific_fields["code"] == "SECURITY_POLICY_BLOCKED"
    body = pe.to_dict()
    assert body["message"] == pe.message and body["provider_specific_fields"]["classification"] == "RESTRICTED"


def test_hooks_fall_back_to_the_code_when_the_catalog_cannot_load():
    old = os.environ.get("MESSAGES_MODULE")
    os.environ["MESSAGES_MODULE"] = "/nao/existe/user_messages.py"
    ma._MESSAGES = None
    try:
        d = ma._detail("MODEL_ACCESS_DENIED", reason="x", model="m", extra=None)
        assert d == {"error": "MODEL_ACCESS_DENIED", "code": "MODEL_ACCESS_DENIED", "reason": "x", "model": "m"}
    finally:
        ma._MESSAGES = None
        if old is None:
            os.environ.pop("MESSAGES_MODULE")
        else:
            os.environ["MESSAGES_MODULE"] = old


# --- tradução de falhas ----------------------------------------------------------------------------------

def exc_connection(model="local-ai"):
    return litellm.APIConnectionError(message="OllamaException - [Errno 111] Connection refused", llm_provider="ollama_chat", model=model)


def exc_rate_limit():
    response = httpx.Response(429, request=httpx.Request("POST", "https://x"))
    return litellm.RateLimitError(message="quota", llm_provider="gemini", model="gemini", response=response)


def test_local_ai_down_is_explained():
    r = um.translate_failure({"model": "local-ai"}, exc_connection())
    assert r.status_code == 503 and r.detail["code"] == "LOCAL_AI_UNAVAILABLE" and "IA Local" in r.detail["error"]
    r = um.translate_failure({"model": "auto"}, litellm.Timeout(message="timed out", model="x", llm_provider="ollama_chat"))
    assert r.detail["code"] == "LOCAL_AI_UNAVAILABLE"


def test_external_provider_failures_name_the_model():
    r = um.translate_failure({"model": "gemini"}, exc_connection("gemini"))
    assert r.status_code == 503 and r.detail["code"] == "PROVIDER_UNAVAILABLE" and "gemini" in r.detail["error"]
    r = um.translate_failure({"model": "gemini"}, exc_rate_limit())
    assert r.status_code == 429 and r.detail["code"] == "PROVIDER_UNAVAILABLE"


def test_our_own_errors_are_not_rewritten():
    ours = um.HTTPException(status_code=403, detail=um.error_detail("SECURITY_POLICY_BLOCKED"))
    assert um.translate_failure({"model": "gemini"}, ours) is None
    quota = um.HTTPException(status_code=429, detail=um.error_detail("TOKEN_QUOTA_EXCEEDED", model="gemini"))
    assert um.translate_failure({"model": "gemini"}, quota) is None


def test_gateway_rate_limit_becomes_friendly():
    r = um.translate_failure({"model": "gemini"}, um.HTTPException(status_code=429, detail="Max parallel request limit reached"))
    assert r.status_code == 429 and r.detail["code"] == "RATE_LIMITED"
    r = um.translate_failure({"model": "gemini"}, um.HTTPException(status_code=429, detail={"error": "Crossed TPM limit"}))
    assert r.detail["code"] == "RATE_LIMITED"


def test_other_errors_keep_the_original():
    assert um.translate_failure({"model": "gemini"}, ValueError("bug")) is None
    assert um.translate_failure({"model": "gemini"}, um.HTTPException(status_code=403, detail="Forbidden")) is None
    bad = litellm.BadRequestError(message="prompt inválido", model="gemini", llm_provider="gemini")
    assert um.translate_failure({"model": "gemini"}, bad) is None


def test_failure_hook_returns_replacement_or_none_and_never_raises():
    hook = um.UserMessages()
    r = run(hook.async_post_call_failure_hook({"model": "local-ai"}, exc_connection(), None))
    assert r.detail["code"] == "LOCAL_AI_UNAVAILABLE"
    assert run(hook.async_post_call_failure_hook({"model": "gemini"}, ValueError("x"), None)) is None
    assert run(hook.async_post_call_failure_hook(None, exc_connection(), None)).detail["code"] == "PROVIDER_UNAVAILABLE"


# --- aviso de redirecionamento -----------------------------------------------------------------------------

from litellm.types.utils import Choices, Delta, Message, ModelResponse, ModelResponseStream, StreamingChoices  # noqa: E402


def decision(requested="gemini", effective="local-ai", reason="SECURITY_POLICY", **extra):
    return {"metadata": {"spend_logs_metadata": {"requested_model": requested, "effective_model": effective,
                                                 "routing_reason": reason, **extra}}}


def reply(text="Olá! Posso ajudar."):
    return ModelResponse(model="local-ai", choices=[Choices(index=0, finish_reason="stop", message=Message(role="assistant", content=text))])


def stream_chunk(content=None, role=None):
    return ModelResponseStream(model="local-ai", choices=[StreamingChoices(index=0, delta=Delta(content=content, role=role))])


async def collect(hook, chunks, data):
    async def source():
        for c in chunks:
            yield c
    return [c async for c in hook.async_post_call_streaming_iterator_hook(None, source(), data)]


def test_notice_only_when_a_policy_replaced_the_chosen_external_model():
    assert "gemini" in um.notice_text(decision()) and "IA Local" in um.notice_text(decision())
    for reason in ("TOKEN_QUOTA_EXCEEDED", "BUDGET_EXCEEDED", "QUOTA_CHECK_UNAVAILABLE"):
        assert um.notice_text(decision(reason=reason)), reason
    assert "cota" in um.notice_text(decision(reason="TOKEN_QUOTA_EXCEEDED"))
    assert um.notice_text(decision(reason="DIRECT")) is None                       # sem redirecionamento
    assert um.notice_text(decision(reason="AUTO")) is None                         # o `auto` escolhe sozinho
    assert um.notice_text(decision(requested="auto")) is None
    assert um.notice_text(decision(requested="local-ai")) is None                  # já era a IA Local
    assert um.notice_text(decision(effective="gemini")) is None                    # nada foi trocado pela IA Local
    assert um.notice_text(decision(blocked=True)) is None                          # bloqueio é erro, não resposta
    assert um.notice_text({}) is None and um.notice_text(None) is None and um.notice_text({"metadata": None}) is None


def test_notice_can_be_turned_off_in_messages_yaml():
    old = um.STORE
    try:
        um.STORE = um.CatalogStore(write("version: 1\nnotices: {enabled: false}"))
        assert um.notice_text(decision()) is None and um.notices_enabled() is False
    finally:
        um.STORE = old
    assert um.notice_text(decision())


def test_success_hook_prefixes_a_copy_and_leaves_the_original_untouched():
    original = reply("Resposta da IA Local.")
    out = run(um.UserMessages().async_post_call_success_hook(decision(), None, original))
    text = out.choices[0].message.content
    assert text.startswith("ℹ️ Esta resposta foi gerada pela IA Local") and text.endswith("\n\nResposta da IA Local.")
    assert original.choices[0].message.content == "Resposta da IA Local."          # o registro de auditoria usa o original
    assert out is not original and out.model == original.model and out.choices[0].finish_reason == "stop"


def test_success_hook_returns_none_when_there_is_nothing_to_do():
    hook = um.UserMessages()
    assert run(hook.async_post_call_success_hook(decision(reason="DIRECT"), None, reply())) is None
    assert run(hook.async_post_call_success_hook(decision(), None, reply(""))) is None            # sem texto (ex.: só chamada de ferramenta)
    assert run(hook.async_post_call_success_hook(decision(), None, object())) is None             # resposta de outro tipo: não quebra


def test_streaming_prefixes_only_the_first_chunk_with_text():
    chunks = [stream_chunk(role="assistant"), stream_chunk("Ol"), stream_chunk("á!"), stream_chunk()]
    out = run(collect(um.UserMessages(), chunks, decision()))
    assert len(out) == 4
    assert out[0] is chunks[0]                                                      # pedaço só com o papel: intacto
    first = out[1].choices[0].delta.content
    assert first.startswith("ℹ️ Esta resposta") and first.endswith("\n\nOl")
    assert out[2] is chunks[2] and out[3] is chunks[3]                              # o resto passa direto
    assert chunks[1].choices[0].delta.content == "Ol"                               # o original (usado no registro) não muda
    full = "".join((c.choices[0].delta.content or "") for c in out)
    assert full.endswith("\n\nOlá!") and full.count("ℹ️") == 1


def test_streaming_without_notice_passes_everything_through_unchanged():
    chunks = [stream_chunk(role="assistant"), stream_chunk("Olá")]
    out = run(collect(um.UserMessages(), chunks, decision(reason="DIRECT")))
    assert all(a is b for a, b in zip(out, chunks)) and len(out) == 2


def test_streaming_without_any_text_never_fails():
    chunks = [stream_chunk(role="assistant"), stream_chunk()]
    out = run(collect(um.UserMessages(), chunks, decision()))
    assert out == chunks


def test_conversation_with_the_notice_stays_public_for_the_next_turn():
    # O aviso vira parte do histórico e é reclassificado nos turnos seguintes: não pode "contaminar" a conversa.
    for reason in um.NOTICE_KEYS:
        notice = um.notice_text(decision(reason=reason))
        history = notice + "\n\nO prazo do contrato é de 12 meses."
        assert not sr.local_findings(SECURITY, notice), reason
        assert not [f for f in sr.local_findings(SECURITY, history) if f.reason.startswith("keyword:")], reason


if __name__ == "__main__" or True:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ✔ {name}")
        except Exception:
            failed += 1
            print(f"  ✘ {name}")
            traceback.print_exc()
    print(f"\nResultado: {len(tests) - failed} ok, {failed} falha(s)")
    sys.exit(1 if failed else 0)
