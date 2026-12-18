"""Testes unitários do policyctl explain (litellm/tools/policyexplain.py).

Executados no container do gateway, sem pytest:

    tests/run-unit.sh policyexplain

O explain usa as classes REAIS dos hooks; aqui se confere que as decisões batem com o comportamento
documentado (as mesmas expectativas dos testes de fumaça), que a ordem dos passos acompanha o config.yaml
e que a saída é segura (trechos mascarados, nada gravado).
"""

import io
import json
import logging
import os
import shutil
import sys
import tempfile
import traceback
from contextlib import redirect_stdout

import yaml

logging.disable(logging.CRITICAL)
os.environ["LOCAL_AI_URL"] = "http://gpu.corp.local:11434"
os.environ["LOCAL_AI_MODEL"] = "qwen2.5:3b"
for var in ("SECURITY_POLICY_PATH", "MODEL_ACCESS_POLICY_PATH", "QUOTA_POLICY_PATH", "ROUTING_POLICY_PATH"):
    os.environ[var] = "/nao/existe.yaml"

sys.path.insert(0, "/app/tools")
import policyctl  # noqa: E402
import policyexplain  # noqa: E402

REAL = "/app/policies"
ANA = "ana.teste@corporate-ai.local"        # DEVELOPER: auto, local-ai, gemini
BRUNO = "bruno.teste@corporate-ai.local"    # FINANCE: auto, local-ai
CONFIDENTIAL = "Analise o contrato confidencial do cliente XPTO e liste os riscos."
SECRET = "A senha do servidor de produção é Prod@2026! Compare as opções de rotação."
PUBLIC = "Explique a diferença entre herança e composição em orientação a objetos."


def explain(user, model, text, policy_dir=REAL, **kwargs):
    kwargs.setdefault("presidio", False)          # sem rede nos testes
    return policyexplain.run_simulation(policy_dir, user, model, text, **kwargs)


def stage(result, name):
    return next(s for s in result["stages"] if s["stage"] == name)


# --- decisões ------------------------------------------------------------------------------------------------

def test_secret_is_blocked_before_any_model():
    r = explain(ANA, "gemini", SECRET)
    assert r["final"]["status"] == 403 and r["final"]["code"] == "SECURITY_POLICY_BLOCKED"
    assert r["final"]["blocked_by"] == "segurança" and "senha ou chave" in r["final"]["message"]
    assert r["security"]["classification"] == "RESTRICTED"
    assert any("credencial-declarada" in x for x in r["security"]["security_reasons"])
    assert stage(r, "acesso")["outcome"] == "passou" and stage(r, "segurança")["outcome"] == "bloqueou"


def test_confidential_content_with_external_model_goes_to_local_ai_with_notice():
    r = explain(ANA, "gemini", CONFIDENTIAL)
    assert r["final"]["status"] == 200 and r["final"]["effective_model"] == "local-ai"
    assert r["routing_reason"] == "SECURITY_POLICY" and r["security"]["classification"] == "CONFIDENTIAL"
    assert stage(r, "segurança")["outcome"] == "redirecionou" and stage(r, "segurança")["from"] == "gemini"
    assert "gemini" in r["user_notice"] and "IA Local" in r["user_notice"]


def test_same_confidential_content_asked_to_local_ai_is_not_redirected():
    r = explain(ANA, "local-ai", CONFIDENTIAL)
    assert r["final"]["effective_model"] == "local-ai" and r["routing_reason"] in (None, "DIRECT")
    assert "user_notice" not in r


def test_public_content_reaches_the_external_model():
    r = explain(ANA, "gemini", PUBLIC)
    assert r["final"]["status"] == 200 and r["final"]["effective_model"] == "gemini"
    assert r["security"]["classification"] == "PUBLIC"
    assert any("semântico" in n for n in r["notes"])               # o aviso de que o classificador não foi consultado


def test_model_not_allowed_for_group():
    r = explain(BRUNO, "gemini", PUBLIC)
    assert r["final"]["status"] == 403 and r["final"]["code"] == "MODEL_ACCESS_DENIED" and r["final"]["blocked_by"] == "acesso"
    assert "gemini" in r["final"]["message"] and "FINANCE" in r["groups"]
    assert stage(r, "acesso")["reason"] == "model_not_allowed"


def test_unknown_user_gets_default_group():
    r = explain("desconhecido@corp.local", "gemini", PUBLIC)
    assert r["groups"] == ["USER"] and "gemini" in r["allowed_models"] and r["final"]["effective_model"] == "gemini"


def test_auto_simple_vs_complex_and_group_limits():
    simple = explain(ANA, "auto", "Quanto é 15% de 200?")
    assert simple["final"]["effective_model"] == "local-ai" and simple["auto"]["tier"] == "simple"
    complex_text = ("Analise detalhadamente a arquitetura e compare os trade-offs entre microsserviços e monólito, "
                    "avalie as vantagens e desvantagens e projete um plano de migração passo a passo. " * 6)   # > 800 caracteres
    ana = explain(ANA, "auto", complex_text)
    assert ana["final"]["effective_model"] == "gemini" and ana["auto"]["tier"] == "complex" and ana["auto"]["score"] >= 4
    bruno = explain(BRUNO, "auto", complex_text)
    assert bruno["final"]["effective_model"] == "local-ai" and bruno["auto"]["excluded"].get("gemini") == "permission"


def test_exhausted_quota_falls_back_to_local_ai_with_notice():
    d = tempfile.mkdtemp()
    try:
        for name in os.listdir(REAL):
            if name.endswith(".yaml"):
                shutil.copy(f"{REAL}/{name}", d)
        text = open(f"{d}/quotas.yaml").read().rstrip("\n")
        text += "\n  - {name: teste-zero, applies_to: 'user:" + ANA + "', models: [gemini], period: weekly, max_tokens: 0, action: LOCAL_FALLBACK}\n"
        open(f"{d}/quotas.yaml", "w").write(text)
        r = explain(ANA, "gemini", PUBLIC, policy_dir=d)
        assert r["final"]["effective_model"] == "local-ai" and r["routing_reason"] == "TOKEN_QUOTA_EXCEEDED"
        assert r["quota_rule"] == "teste-zero" and "cota de tokens" in r["user_notice"]
        # Com ação BLOCK a mesma regra bloqueia com a mensagem de cota.
        open(f"{d}/quotas.yaml", "w").write(text.replace("action: LOCAL_FALLBACK", "action: BLOCK"))
        r = explain(ANA, "gemini", PUBLIC, policy_dir=d)
        assert r["final"]["status"] == 429 and r["final"]["code"] == "TOKEN_QUOTA_EXCEEDED" and r["final"]["blocked_by"] == "cota"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_candidate_policy_directory_changes_the_decision_without_touching_the_live_one():
    d = tempfile.mkdtemp()
    try:
        for name in os.listdir(REAL):
            if name.endswith(".yaml"):
                shutil.copy(f"{REAL}/{name}", d)
        text = open(f"{d}/model-access.yaml").read().replace("FINANCE:\n    models: [auto, local-ai]", "FINANCE:\n    models: [auto, local-ai, gemini]")
        open(f"{d}/model-access.yaml", "w").write(text)
        assert explain(BRUNO, "gemini", PUBLIC, policy_dir=d)["final"]["status"] == 200        # candidata libera
        assert explain(BRUNO, "gemini", PUBLIC)["final"]["status"] == 403                      # a em uso continua negando
    finally:
        shutil.rmtree(d, ignore_errors=True)


class FakeUsage:
    """Consumo fixo (1,2 milhão de tokens, US$ 4): substitui a leitura do banco."""

    def __init__(self):
        self.seen = []

    def query(self, start, end, user, models, excluded):
        self.seen.append((start, end, user, models, excluded))
        return 1200000, 4.0

    async def total(self, start, end, user, models, excluded):
        return self.query(start, end, user, models, excluded)


def test_quota_status_shows_effective_rules_with_override_and_real_usage():
    d = tempfile.mkdtemp()
    try:
        for name in os.listdir(REAL):
            if name.endswith(".yaml"):
                shutil.copy(f"{REAL}/{name}", d)
        text = open(f"{d}/quotas.yaml").read().rstrip("\n")
        text += "\n  - {name: ana-mais, applies_to: 'user:" + ANA + "', models: [gemini], period: monthly, max_tokens: 2000000, mode: override}\n"
        open(f"{d}/quotas.yaml", "w").write(text)
        fake = FakeUsage()
        seen = fake.seen
        r = explain(ANA, "gemini", PUBLIC, policy_dir=d, quota=True, usage=fake)
        rows = r["quota_status"]["gemini"]
        names = sorted(s["rule"] for s in rows)
        assert names == ["ana-mais", "externo-mensal-empresa"], names                 # a geral por usuário foi substituída; o teto da empresa fica
        ana = next(s for s in rows if s["rule"] == "ana-mais")
        assert ana["used_tokens"] == 1200000 and ana["remaining_tokens"] == 800000 and round(ana["tokens_pct"]) == 60 and not ana["exceeded"]
        scopes = {u for _, _, u, _, _ in seen}
        assert None in scopes and ANA in scopes                                          # global soma todos (sem usuário); as demais, o usuário
        assert r["final"]["effective_model"] == "gemini"
        text_out = policyexplain.render(r)
        assert "Cota de gemini" in text_out and "ana-mais" in text_out and "1.200.000/2.000.000 tokens (60%)" in text_out
        r2 = explain(ANA, "local-ai", PUBLIC, policy_dir=d, quota=True, usage=fake)
        assert r2["quota_status"]["local-ai"] == "ilimitado" and "sem limite" in policyexplain.render(r2)
    finally:
        shutil.rmtree(d, ignore_errors=True)


# --- ordem dos passos, apresentação e segurança da saída ------------------------------------------------------------

def test_stage_order_follows_config_yaml_callbacks():
    callbacks = yaml.safe_load(open("/app/config.yaml"))["litellm_settings"]["callbacks"]
    order = [c.split(".")[1] for c in callbacks]
    mapping = {"acesso": "model_access", "segurança": "security_router", "auto": "model_router", "cota": "quota_policy"}
    stages = [mapping[s["stage"]] for s in explain(ANA, "local-ai", PUBLIC)["stages"]]
    assert stages == [m for m in order if m in stages], (stages, order)


def test_show_match_masks_the_secret_and_is_off_by_default():
    plain = explain(ANA, "gemini", "A senha do servidor é Prod@2026Segura!")
    assert "matches" not in plain["security"]
    shown = explain(ANA, "gemini", "A senha do servidor é Prod@2026Segura!", show_match=True)
    matches = shown["security"]["matches"]
    assert any(k.startswith("regex:credencial") for k in matches)
    assert all("Segura" not in v for v in matches.values()), matches            # o trecho vem mascarado


def test_render_is_readable_and_never_contains_the_text():
    text = "A senha do servidor é Prod@2026Segura! Resuma."
    out = policyexplain.render(explain(ANA, "gemini", text))
    assert "RESULTADO: BLOQUEADO por segurança" in out and "SECURITY_POLICY_BLOCKED" in out and "Mensagem ao usuário" in out
    assert "Prod@2026Segura" not in out
    ok = policyexplain.render(explain(ANA, "gemini", CONFIDENTIAL))
    assert "RESULTADO: atendido por local-ai" in ok and "Aviso ao usuário" in ok


def test_json_output_is_valid_json():
    data = json.loads(policyexplain.to_json(explain(BRUNO, "gemini", PUBLIC)))
    assert data["final"]["status"] == 403 and data["user"] == BRUNO


def test_explain_nothing_is_written(tmp=None):
    before = sorted(os.listdir(REAL))
    explain(ANA, "gemini", SECRET)
    assert sorted(os.listdir(REAL)) == before


# --- linha de comando ---------------------------------------------------------------------------------------------------

def run_cli(*args, stdin=None):
    buffer, old = io.StringIO(), sys.stdin
    if stdin is not None:
        sys.stdin = io.StringIO(stdin)
    try:
        with redirect_stdout(buffer):
            code = policyctl.main(list(args))
    finally:
        sys.stdin = old
    return code, buffer.getvalue()


def test_cli_explain_text_stdin_and_exit_codes():
    code, out = run_cli("explain", "--user", ANA, "--model", "gemini", "--no-presidio", "--text", SECRET)
    assert code == 0 and "BLOQUEADO" in out
    code, out = run_cli("explain", "--user", ANA, "--model", "gemini", "--no-presidio", stdin=PUBLIC)
    assert code == 0 and "atendido por gemini" in out
    code, out = run_cli("explain", "--user", ANA, "--model", "gemini", "--no-presidio", "--json", "--text", PUBLIC)
    assert code == 0 and json.loads(out)["final"]["effective_model"] == "gemini"


def test_cli_explain_refuses_invalid_policy():
    d = tempfile.mkdtemp()
    try:
        for name in os.listdir(REAL):
            if name.endswith(".yaml"):
                shutil.copy(f"{REAL}/{name}", d)
        open(f"{d}/quotas.yaml", "w").write("version: 1\nrules: [quebrado\n")
        code, out = run_cli("explain", "--user", ANA, "--model", "gemini", "--dir", d, "--text", "oi")
        assert code == 1 and "YAML inválido" in out and "fail-closed" in out
    finally:
        shutil.rmtree(d, ignore_errors=True)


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
