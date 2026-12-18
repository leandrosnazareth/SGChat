"""Testes unitários do policyctl (litellm/tools/policylib.py e policyctl.py): validação das políticas.

Executados no container do gateway, sem pytest:

    tests/run-unit.sh policyctl

Cada caso parte de uma CÓPIA das políticas reais do repositório e a estraga de um jeito específico.
"""

import importlib.util
import io
import logging
import os
import shutil
import sys
import tempfile
import traceback
from contextlib import redirect_stdout

logging.disable(logging.CRITICAL)
os.environ["LOCAL_AI_URL"] = "http://gpu.corp.local:11434"
os.environ["LOCAL_AI_MODEL"] = "qwen2.5:3b"
for var in ("SECURITY_POLICY_PATH", "MODEL_ACCESS_POLICY_PATH", "QUOTA_POLICY_PATH", "ROUTING_POLICY_PATH"):
    os.environ[var] = "/nao/existe.yaml"

sys.path.insert(0, "/app/tools")
import policylib  # noqa: E402
import policyctl  # noqa: E402

REAL = "/app/policies"
CONFIG = "/app/config.yaml"
AUDIT_DIR = "/app/audit-policy"


def workdir(**edits):
    """Cópia das políticas reais; edits: nome-do-arquivo → função(texto) → texto novo (ou None para apagar)."""
    d = tempfile.mkdtemp()
    for name in os.listdir(REAL):
        if name.endswith(".yaml"):
            shutil.copy(os.path.join(REAL, name), d)
    for name, fn in edits.items():
        path = os.path.join(d, name)
        if fn is None:
            os.remove(path)
        else:
            text = fn(open(path, encoding="utf-8").read())
            open(path, "w", encoding="utf-8").write(text)
    return d


def check(**edits):
    d = workdir(**edits)
    try:
        return policylib.validate(d, CONFIG, AUDIT_DIR)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def has(items, fragment, where=None):
    return any(fragment in msg and (where is None or where in w) for w, msg in items)


def replace(old, new):
    def fn(text):
        assert old in text, f"trecho não encontrado: {old!r}"
        return text.replace(old, new, 1)
    return fn


# --- as políticas do repositório precisam passar ---------------------------------------------------------

def test_shipped_policies_validate_without_errors():
    report = policylib.validate(REAL, CONFIG, AUDIT_DIR)
    assert report.ok, report.errors
    assert report.policies.access is not None and report.policies.security is not None
    assert report.policies.quotas is not None and report.policies.routing is not None
    assert report.policies.messages is not None and report.policies.audit is not None
    assert {"local-ai", "gemini", "auto"} <= report.policies.models


def test_shipped_policies_have_no_warnings():
    report = policylib.validate(REAL, CONFIG, AUDIT_DIR)
    assert not report.warnings, report.warnings


# --- cada arquivo ----------------------------------------------------------------------------------------

def test_yaml_syntax_error_names_file_and_line():
    r = check(**{"quotas.yaml": lambda t: t + "\n  - {name: quebrado\n"})
    assert has(r.errors, "YAML inválido", "quotas.yaml") and has(r.errors, "linha", "quotas.yaml"), r.errors


def test_duplicate_user_is_rejected():
    r = check(**{"model-access.yaml": lambda t: t.rstrip("\n") + "\n  ana.teste@corporate-ai.local: [FINANCE]\n"})
    assert has(r.errors, "chave repetida", "model-access.yaml"), r.errors


def test_missing_required_file_is_an_error_but_messages_is_optional():
    r = check(**{"routing.yaml": None})
    assert has(r.errors, "arquivo ausente", "routing.yaml")
    r = check(**{"messages.yaml": None})
    assert r.ok and has(r.notes, "textos padrão", "messages.yaml")


def test_parser_errors_are_reported_per_file():
    r = check(**{"model-access.yaml": replace("default_group: USER", "default_group: NAO_EXISTE")})
    assert has(r.errors, "default_group", "model-access.yaml"), r.errors
    r = check(**{"quotas.yaml": replace("period: monthly", "period: anual")})
    assert has(r.errors, "period", "quotas.yaml"), r.errors
    r = check(**{"messages.yaml": lambda t: t.replace("messages: {}", "messages:\n  CODIGO_INEXISTENTE: x")})
    assert has(r.errors, "desconhecido", "messages.yaml"), r.errors


def test_user_with_unknown_group_is_rejected():
    r = check(**{"model-access.yaml": replace("[DEVELOPER]", "[DEV]")})
    assert has(r.errors, "inexistente", "model-access.yaml"), r.errors


# --- referências entre arquivos ----------------------------------------------------------------------------

def test_unknown_model_in_group():
    r = check(**{"model-access.yaml": replace("FINANCE:\n    models: [auto, local-ai]", "FINANCE:\n    models: [auto, local-ai, gpt-9]")})
    assert has(r.errors, "'gpt-9'", "model-access.yaml"), r.errors


def test_unknown_model_in_quota_rule_and_routing():
    r = check(**{"quotas.yaml": replace("models: [gemini]", "models: [gemini, claude-x]")})
    assert has(r.errors, "'claude-x'", "quotas.yaml"), r.errors
    r = check(**{"routing.yaml": replace("gemini:   {quality: 4, cost: 1}", "gemini:   {quality: 4, cost: 1}\n  novo-modelo: {quality: 5, cost: 2}")})
    assert has(r.errors, "'novo-modelo'", "routing.yaml"), r.errors


def test_unknown_security_local_model():
    r = check(**{"security.yaml": lambda t: t.replace("local_models: [local-ai]", "local_models: [local-ai, fantasma]")})
    assert has(r.errors, "'fantasma'", "security.yaml"), r.errors


def test_audit_role_must_be_a_group():
    d = tempfile.mkdtemp()
    shutil.copy(os.path.join(AUDIT_DIR, "policy.yaml"), d)
    text = open(os.path.join(d, "policy.yaml")).read().replace("  AUDITOR: [SEARCH_CONVERSATIONS]", "  AUDITORIA: [SEARCH_CONVERSATIONS]")
    open(os.path.join(d, "policy.yaml"), "w").write(text)
    try:
        r = policylib.validate(REAL, CONFIG, d)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    assert has(r.errors, "'AUDITORIA'", "audit-portal"), r.errors


def test_group_without_local_ai_gets_a_warning():
    r = check(**{"model-access.yaml": replace("FINANCE:\n    models: [auto, local-ai]", "FINANCE:\n    models: [auto]")})
    assert r.ok and has(r.warnings, "FINANCE", "model-access.yaml") and has(r.warnings, "local-ai"), r.warnings


def test_quota_rule_for_unknown_group_or_user_warns():
    extra = "  - {name: grupo-fantasma, applies_to: 'group:FANTASMA', models: [gemini], period: monthly, max_tokens: 10}\n" \
            "  - {name: usuario-desconhecido, applies_to: 'user:ninguem@corp.local', models: [gemini], period: monthly, max_tokens: 10}\n"
    r = check(**{"quotas.yaml": lambda t: t.rstrip("\n") + "\n" + extra})
    assert r.ok and has(r.warnings, "FANTASMA", "quotas.yaml") and has(r.warnings, "ninguem@corp.local", "quotas.yaml"), r.warnings


def test_override_that_drops_a_cost_limit_gets_a_warning():
    extra = "  - {name: ana-mais, applies_to: 'user:ana.teste@corporate-ai.local', models: [gemini], period: monthly, max_tokens: 2000000, mode: override}\n"
    r = check(**{"quotas.yaml": lambda t: t.rstrip("\n") + "\n" + extra})
    assert r.ok and has(r.warnings, "REMOVE o limite de US$ 20", "quotas.yaml") and has(r.warnings, "externo-mensal-por-usuario"), r.warnings
    kept = extra.replace("max_tokens: 2000000,", "max_tokens: 2000000, max_cost_usd: 40,")
    r = check(**{"quotas.yaml": lambda t: t.rstrip("\n") + "\n" + kept})
    assert r.ok and not r.warnings, r.warnings


def test_override_without_anything_to_replace_is_only_a_note():
    extra = "  - {name: so-semanal, applies_to: 'user:ana.teste@corporate-ai.local', models: [gemini], period: weekly, max_tokens: 10, mode: override}\n"
    r = check(**{"quotas.yaml": lambda t: t.rstrip("\n") + "\n" + extra})
    assert r.ok and not r.warnings and has(r.notes, "override sem regra mais geral", "quotas.yaml"), (r.warnings, r.notes)


# --- textos das mensagens --------------------------------------------------------------------------------------

def test_notice_with_internal_ip_is_an_error():
    yaml_text = "messages:\n  NOTICE.TOKEN_QUOTA_EXCEEDED: \"ℹ️ Gerada pela IA Local. Veja o consumo em https://192.168.1.20:3095 agora mesmo.\""
    r = check(**{"messages.yaml": lambda t: t.replace("messages: {}", yaml_text)})
    assert has(r.errors, "NOTICE.TOKEN_QUOTA_EXCEEDED", "messages.yaml"), r.errors


def test_notice_with_sensitive_word_is_an_error_but_error_text_only_warns():
    notice = "messages:\n  NOTICE.SECURITY_POLICY: \"ℹ️ Gerada pela IA Local porque o conteúdo é confidencial para a empresa.\""
    r = check(**{"messages.yaml": lambda t: t.replace("messages: {}", notice)})
    assert has(r.errors, "NOTICE.SECURITY_POLICY", "messages.yaml") and has(r.errors, "keyword:confidencial"), r.errors
    text = "messages:\n  RATE_LIMITED: \"Muito uso. Isto é sigiloso, aguarde um instante.\""
    r = check(**{"messages.yaml": lambda t: t.replace("messages: {}", text)})
    assert r.ok and has(r.warnings, "RATE_LIMITED", "messages.yaml"), (r.errors, r.warnings)


# --- linha de comando ------------------------------------------------------------------------------------------

def run_cli(*args):
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = policyctl.main(list(args))
    return code, buffer.getvalue()


def test_cli_exit_codes_and_output():
    code, out = run_cli("validate", "--dir", REAL, "--config", CONFIG, "--audit-dir", AUDIT_DIR)
    assert code == 0 and "OK: 0 erro(s), 0 aviso(s)." in out, out
    d = workdir(**{"quotas.yaml": replace("period: monthly", "period: anual")})
    try:
        code, out = run_cli("validate", "--dir", d, "--config", CONFIG, "--audit-dir", AUDIT_DIR)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    assert code == 1 and "✘ ERRO" in out and "FALHOU" in out, out


def test_cli_strict_turns_warnings_into_failure():
    d = workdir(**{"model-access.yaml": replace("FINANCE:\n    models: [auto, local-ai]", "FINANCE:\n    models: [auto]")})
    try:
        code, out = run_cli("validate", "--dir", d, "--config", CONFIG, "--audit-dir", AUDIT_DIR)
        assert code == 0 and "⚠ AVISO" in out, out
        code, _ = run_cli("validate", "--dir", d, "--config", CONFIG, "--audit-dir", AUDIT_DIR, "--strict")
        assert code == 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_cli_bad_usage_exits_2():
    try:
        run_cli()
    except SystemExit as exit_:
        assert exit_.code == 2
    else:
        raise AssertionError("deveria sair com 2")


if __name__ == "__main__" or True:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ✔ {name}")
        except BaseException:
            failed += 1
            print(f"  ✘ {name}")
            traceback.print_exc()
    print(f"\nResultado: {len(tests) - failed} ok, {failed} falha(s)")
    sys.exit(1 if failed else 0)
