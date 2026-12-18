"""Testes unitários da edição do bloco gerenciado do quotas.yaml (litellm/tools/policyquotas.py).

Executados no container do gateway, sem pytest:

    tests/run-unit.sh policyquotas
"""

import io
import logging
import os
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout

import yaml

logging.disable(logging.CRITICAL)
os.environ["LOCAL_AI_URL"] = "http://gpu.corp.local:11434"
os.environ["LOCAL_AI_MODEL"] = "qwen2.5:3b"
sys.path.insert(0, "/app/tools")
import policylib  # noqa: E402
import policyctl  # noqa: E402
import policyquotas as pq  # noqa: E402

QC = policylib.hook_module("quota_core")
REAL = open("/app/policies/quotas.yaml", encoding="utf-8").read().replace("\r\n", "\n")

SAMPLE = """# política de cotas (manual)
version: 1
fallback_model: local-ai
unlimited_models: [local-ai]

rules:
  # regra feita à mão
  - name: externo-mensal
    applies_to: all_users
    models: external
    period: monthly
    max_tokens: 1000000
    max_cost_usd: 20
"""


def parse(text):
    return QC.parse_quotas(yaml.load(text, Loader=policylib.UniqueKeyLoader))


def entry(target="x@corp.local", model="ia-a", period="monthly", **kw):
    kw.setdefault("tokens", 100)
    return pq.make_entry(target, model, period, **kw)


# --- o exemplo do cliente: X tem 100 tokens na IA A, 200 na IA B, sem limite na IA Local ---------------------------------

def test_user_has_100_tokens_on_model_a_200_on_model_b_and_local_ai_stays_unlimited():
    text = SAMPLE
    text = pq.edit_rules(text, "upsert", entry=entry(model="ia-a", tokens=100, override=True))
    text = pq.edit_rules(text, "upsert", entry=entry(model="ia-b", tokens=200, override=True))
    cfg = parse(text)
    ia_a = [r for r in cfg.applicable("x@corp.local", ("USER",), "ia-a") if r.target_kind == "user"]
    ia_b = [r for r in cfg.applicable("x@corp.local", ("USER",), "ia-b") if r.target_kind == "user"]
    assert [r.max_tokens for r in ia_a] == [100] and [r.max_tokens for r in ia_b] == [200]
    assert cfg.applicable("x@corp.local", ("USER",), "local-ai") == []                               # sem limite
    # override: a regra geral (1 mi de tokens, US$ 20) deixa de valer para X nesses modelos, mas continua para os outros
    assert [r.name for r in cfg.applicable("x@corp.local", ("USER",), "ia-a")] == ["u-x-corp-local-ia-a-monthly"]
    assert [r.name for r in cfg.applicable("outra@corp.local", ("USER",), "ia-a")] == ["externo-mensal"]


# --- bloco gerenciado ---------------------------------------------------------------------------------------------------------------

def test_first_edit_appends_a_marked_block_and_leaves_manual_rules_untouched():
    out = pq.edit_rules(SAMPLE, "upsert", entry=entry(model="gemini", tokens=100))
    assert out.startswith(SAMPLE.rstrip("\n")) and pq.BEGIN in out and pq.END in out
    assert out.index(pq.BEGIN) > out.index("max_cost_usd: 20") and out.rstrip().endswith(pq.END)
    assert "# regra feita à mão" in out and "# política de cotas (manual)" in out
    names = [r.name for r in parse(out).rules]
    assert names == ["externo-mensal", "u-x-corp-local-gemini-monthly"]
    assert [r["name"] for r in pq.managed_rules(out)] == ["u-x-corp-local-gemini-monthly"]


def test_updating_the_same_rule_replaces_it_and_keeps_order_stable():
    out = pq.edit_rules(SAMPLE, "upsert", entry=entry(model="gemini", tokens=100))
    out = pq.edit_rules(out, "upsert", entry=entry(model="gemini", tokens=999, usd=3))
    out = pq.edit_rules(out, "upsert", entry=entry(target="a@corp.local", model="gemini", tokens=5))
    rules = pq.managed_rules(out)
    assert [r["name"] for r in rules] == ["u-a-corp-local-gemini-monthly", "u-x-corp-local-gemini-monthly"]    # ordenado por nome
    x = next(r for r in rules if r["name"].startswith("u-x"))
    assert x["max_tokens"] == 999 and x["max_cost_usd"] == 3
    assert out.count(pq.BEGIN) == 1 and out.count(pq.END) == 1


def test_remove_managed_rule_and_markers_disappear_with_the_last_one():
    out = pq.edit_rules(SAMPLE, "upsert", entry=entry(model="gemini"))
    out = pq.edit_rules(out, "upsert", entry=entry(model="ia-b"))
    out = pq.edit_rules(out, "remove", name="u-x-corp-local-gemini-monthly")
    assert [r["name"] for r in pq.managed_rules(out)] == ["u-x-corp-local-ia-b-monthly"]
    out = pq.edit_rules(out, "remove", name="u-x-corp-local-ia-b-monthly")
    assert pq.BEGIN not in out and pq.END not in out
    assert out.strip() == SAMPLE.strip()                                    # voltou exatamente ao original


def test_manual_and_unknown_rules_cannot_be_removed():
    out = pq.edit_rules(SAMPLE, "upsert", entry=entry(model="gemini"))
    for name, fragment in (("externo-mensal", "regra manual"), ("nao-existe", "não há regra gerenciada")):
        try:
            pq.edit_rules(out, "remove", name=name)
        except pq.QuotaEditError as err:
            assert fragment in str(err), err
        else:
            raise AssertionError(name)


def test_name_collision_with_a_manual_rule_is_refused():
    manual = SAMPLE.replace("name: externo-mensal", "name: u-x-corp-local-gemini-monthly")
    try:
        pq.edit_rules(manual, "upsert", entry=entry(model="gemini"))
    except pq.QuotaEditError as err:
        assert "regra manual" in str(err)
    else:
        raise AssertionError("colisão de nome")


def test_inline_empty_rules_becomes_a_block_list():
    base = SAMPLE.split("rules:")[0] + "rules: []   # nenhuma ainda\n"
    out = pq.edit_rules(base, "upsert", entry=entry(model="gemini"))
    assert "rules:  # nenhuma ainda" in out and len(parse(out).rules) == 1


def test_unsafe_structures_are_refused_not_corrupted():
    cases = {
        "rules não é o último bloco": SAMPLE + "\nextra:\n  chave: 1\n",
        "sem rules": "version: 1\nfallback_model: local-ai\nunlimited_models: [local-ai]\n",
        "marca de início sem fim": SAMPLE + pq.BEGIN + "\n",
        "marcas fora de ordem": SAMPLE + pq.END + "\n" + pq.BEGIN + "\n",
        "conteúdo depois do bloco": pq.edit_rules(SAMPLE, "upsert", entry=entry(model="gemini")) + "  - {name: depois, applies_to: all_users, models: external, period: daily, max_tokens: 1}\n",
    }
    for label, text in cases.items():
        try:
            pq.edit_rules(text, "upsert", entry=entry(model="gemini"))
        except pq.QuotaEditError:
            continue
        raise AssertionError(f"aceitou: {label}")


def test_crlf_files_keep_crlf():
    crlf = SAMPLE.replace("\n", "\r\n")
    out = pq.edit_rules(crlf, "upsert", entry=entry(model="gemini"))
    assert "\n" not in out.replace("\r\n", "") and parse(out.replace("\r\n", "\n")).rules


def test_real_quotas_policy_stays_valid_with_managed_rules():
    out = pq.edit_rules(REAL, "upsert", entry=entry("bruno.teste@corporate-ai.local", "gemini", "monthly", tokens=2000000, override=True))
    out = pq.edit_rules(out, "upsert", entry=pq.make_entry("group:FINANCE", "external", "daily", usd=5, action="BLOCK"))
    cfg = parse(out)
    assert len(cfg.rules) == len(parse(REAL).rules) + 2
    assert all(line in out for line in REAL.split("\n") if line.strip().startswith("#"))
    listing = pq.list_rules(out)
    assert "[gerenciada]" in listing and "[manual]" in listing and "2 gerenciada(s)" in listing and "substitui regras mais gerais" in listing


# --- validação das entradas -----------------------------------------------------------------------------------------------------------

def test_make_entry_naming_and_targets():
    assert pq.make_entry("Ana.Teste@Corp.Local", "gemini", "weekly", tokens=1)["name"] == "u-ana-teste-corp-local-gemini-weekly"
    assert pq.make_entry("group:FINANCE", "gemini", "daily", usd=1)["applies_to"] == "group:FINANCE"
    assert pq.make_entry("all", "external", "monthly", tokens=1)["name"] == "todos-externos-monthly"
    assert pq.make_entry("all", "gemini", "monthly", tokens=1)["applies_to"] == "all_users"
    e = pq.make_entry("x@c.l", "gemini", "monthly", tokens=10, usd=2.5, action="BLOCK", override=True)
    assert e["mode"] == "override" and e["action"] == "BLOCK" and e["max_cost_usd"] == 2.5


def test_make_entry_rejects_bad_input():
    bad = [("sem-arroba", "gemini", "monthly", {"tokens": 1}), ("x@c.l", "gemini", "anual", {"tokens": 1}),
           ("x@c.l", "gemini", "monthly", {}), ("x@c.l", "gemini", "monthly", {"tokens": -1}),
           ("x@c.l", "gemini", "monthly", {"usd": -1}), ("x@c.l", "gemini", "monthly", {"tokens": 1, "action": "IGNORAR"}),
           ("x@c.l", "mod elo", "monthly", {"tokens": 1}), ("group:A B", "gemini", "monthly", {"tokens": 1}),
           ("x@c.l", "gemini", "monthly", {"tokens": 1.5})]
    for target, model, period, kw in bad:
        try:
            pq.make_entry(target, model, period, **kw)
        except pq.QuotaEditError:
            continue
        raise AssertionError(f"aceitou {target} {model} {period} {kw}")


def test_zero_limit_is_valid_and_means_blocked():
    e = pq.make_entry("x@c.l", "gemini", "monthly", tokens=0)
    out = pq.edit_rules(SAMPLE, "upsert", entry=e)
    assert [r for r in parse(out).rules if r.name == e["name"]][0].max_tokens == 0


# --- linha de comando ------------------------------------------------------------------------------------------------------------------------

def run_cli(args, stdin):
    out, err, old = io.StringIO(), io.StringIO(), sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            code = policyctl.main(args)
    finally:
        sys.stdin = old
    return code, out.getvalue(), err.getvalue()


def test_cli_set_override_and_hint_when_a_general_rule_still_applies():
    code, out, err = run_cli(["quotas-set", "ana.teste@corporate-ai.local", "gemini", "monthly", "--tokens", "100"], REAL)
    assert code == 0 and "u-ana-teste-corporate-ai-local-gemini-monthly" in out
    assert "continuam valendo" in err and "--override" in err and "externo-mensal-por-usuario" in err
    code, out, err = run_cli(["quotas-set", "ana.teste@corporate-ai.local", "gemini", "monthly", "--tokens", "100", "--override"], REAL)
    assert code == 0 and "mode: override" in out and "continuam valendo" not in err


def test_cli_refuses_unlimited_model_and_bad_structure():
    code, out, err = run_cli(["quotas-set", "x@corp.local", "local-ai", "monthly", "--tokens", "1"], REAL)
    assert code == 1 and out == "" and "ilimitado" in err
    code, out, err = run_cli(["quotas-set", "x@corp.local", "gemini", "monthly", "--tokens", "1"], SAMPLE + "\nextra:\n  a: 1\n")
    assert code == 1 and "último bloco" in err


def test_cli_remove_and_list():
    code, out, _ = run_cli(["quotas-set", "x@corp.local", "gemini", "monthly", "--tokens", "7"], REAL)
    code, listing, _ = run_cli(["quotas-list"], out)
    assert code == 0 and "u-x-corp-local-gemini-monthly" in listing and "[gerenciada]" in listing
    code, back, _ = run_cli(["quotas-remove", "u-x-corp-local-gemini-monthly"], out)
    assert code == 0 and back.strip() == REAL.strip()
    code, _, err = run_cli(["quotas-remove", "externo-mensal-por-usuario"], out)
    assert code == 1 and "manual" in err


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
