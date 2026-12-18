"""Testes unitários do núcleo de cotas (litellm/custom/quota_core.py): precedência `override`, períodos e status.

Executados no container do gateway, sem pytest:

    tests/run-unit.sh quota_core

O comportamento original (mode: add) é coberto por test_quota_policy.py, que continua passando inalterado.
"""

import importlib.util
import logging
import os
import sys
import traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import yaml

logging.disable(logging.CRITICAL)
os.environ["LOCAL_AI_URL"] = "http://gpu.corp.local:11434"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


qc = load("custom.quota_core", "/app/custom/quota_core.py")
SP = ZoneInfo("America/Sao_Paulo")


def config(rules_yaml: str):
    return qc.parse_quotas(yaml.safe_load("version: 1\nfallback_model: local-ai\nunlimited_models: [local-ai]\nrules:\n" + rules_yaml))


def names(rules):
    return [r.name for r in rules]


BASE = """
  - {name: geral-mensal, applies_to: all_users, models: external, period: monthly, max_tokens: 700000, max_cost_usd: 20}
  - {name: geral-diaria, applies_to: all_users, models: [gemini], period: daily, max_tokens: 50000}
  - {name: financas-mensal, applies_to: 'group:FINANCE', models: [gemini], period: monthly, max_tokens: 100000}
  - {name: empresa, applies_to: global, models: external, period: monthly, max_cost_usd: 200}
"""


# --- precedência ------------------------------------------------------------------------------------------------

def test_without_override_everything_adds_up_like_before():
    cfg = config(BASE)
    assert names(cfg.applicable("x@c.l", ("FINANCE",), "gemini")) == ["geral-mensal", "geral-diaria", "financas-mensal", "empresa"]
    assert names(cfg.applicable("x@c.l", ("USER",), "gemini")) == ["geral-mensal", "geral-diaria", "empresa"]
    assert cfg.applicable("x@c.l", ("USER",), "local-ai") == []                    # ilimitado
    assert all(r.mode == "add" for r in cfg.rules)


def test_user_override_replaces_general_rule_for_same_model_and_period_only():
    cfg = config(BASE + "  - {name: bruno-mensal, applies_to: 'user:bruno@c.l', models: [gemini], period: monthly, max_tokens: 2000000, mode: override}\n")
    bruno = names(cfg.applicable("bruno@c.l", ("FINANCE",), "gemini"))
    # a mensal geral E a do grupo somem (menos específicas); a diária (outro período) e o teto da empresa continuam
    assert bruno == ["geral-diaria", "empresa", "bruno-mensal"], bruno
    assert "geral-mensal" not in bruno and "financas-mensal" not in bruno
    other = names(cfg.applicable("ana@c.l", ("FINANCE",), "gemini"))
    assert "geral-mensal" in other and "financas-mensal" in other and "bruno-mensal" not in other      # outros usuários: nada muda


def test_override_can_lower_as_well_as_raise_the_limit():
    # "o usuário X tem 100 tokens no modelo A": a regra do usuário substitui a geral (que era maior).
    cfg = config(BASE + "  - {name: x-gemini, applies_to: 'user:x@c.l', models: [gemini], period: monthly, max_tokens: 100, mode: override}\n")
    applicable = cfg.applicable("x@c.l", ("USER",), "gemini")
    assert [r for r in applicable if r.period == "monthly" and r.target_kind != "global"][0].max_tokens == 100
    assert len([r for r in applicable if r.period == "monthly" and r.target_kind != "global"]) == 1


def test_override_does_not_touch_other_models():
    cfg = config(BASE + "  - {name: ana-claude, applies_to: 'user:ana@c.l', models: [claude], period: monthly, max_tokens: 5, mode: override}\n")
    gemini = names(cfg.applicable("ana@c.l", ("USER",), "gemini"))
    assert "geral-mensal" in gemini and "ana-claude" not in gemini                    # `external` geral segue valendo para o gemini
    claude = names(cfg.applicable("ana@c.l", ("USER",), "claude"))
    assert "ana-claude" in claude and "geral-mensal" not in claude                    # …mas é substituída para o claude


def test_global_is_never_replaced_and_cannot_override():
    cfg = config(BASE + "  - {name: x-mensal, applies_to: 'user:x@c.l', models: [gemini], period: monthly, max_tokens: 9999999, max_cost_usd: 9999, mode: override}\n")
    assert "empresa" in names(cfg.applicable("x@c.l", ("USER",), "gemini"))
    try:
        config("  - {name: g, applies_to: global, models: external, period: monthly, max_cost_usd: 1, mode: override}\n")
    except qc.QuotaPolicyError as err:
        assert "global" in str(err)
    else:
        raise AssertionError("global não pode ter override")


def test_group_override_beats_all_users_but_loses_to_user_override():
    cfg = config(BASE + "  - {name: fin-ov, applies_to: 'group:FINANCE', models: [gemini], period: monthly, max_tokens: 300000, mode: override}\n"
                        "  - {name: bruno-ov, applies_to: 'user:bruno@c.l', models: [gemini], period: monthly, max_tokens: 900000, mode: override}\n")
    finance_user = names(cfg.applicable("carla@c.l", ("FINANCE",), "gemini"))
    assert "fin-ov" in finance_user and "geral-mensal" not in finance_user and "financas-mensal" in finance_user      # a `add` do mesmo nível convive
    bruno = names(cfg.applicable("bruno@c.l", ("FINANCE",), "gemini"))
    assert "bruno-ov" in bruno and "fin-ov" not in bruno and "financas-mensal" not in bruno and "geral-mensal" not in bruno


def test_same_level_overrides_add_up():
    cfg = config(BASE + "  - {name: g1, applies_to: 'group:A', models: [gemini], period: monthly, max_tokens: 10, mode: override}\n"
                        "  - {name: g2, applies_to: 'group:B', models: [gemini], period: monthly, max_tokens: 20, mode: override}\n")
    got = names(cfg.applicable("u@c.l", ("A", "B"), "gemini"))
    assert "g1" in got and "g2" in got and "geral-mensal" not in got


def test_override_replaces_the_whole_rule_including_cost_limit():
    cfg = config(BASE + "  - {name: so-tokens, applies_to: 'user:x@c.l', models: [gemini], period: monthly, max_tokens: 5, mode: override}\n")
    monthly = [r for r in cfg.applicable("x@c.l", ("USER",), "gemini") if r.period == "monthly" and r.target_kind == "user"]
    assert monthly[0].max_cost_usd is None                                             # o limite de US$ da geral não vale mais


def test_suppressed_by_reports_what_an_override_replaces():
    cfg = config(BASE + "  - {name: x-ov, applies_to: 'user:x@c.l', models: [gemini], period: monthly, max_tokens: 5, mode: override}\n")
    rule = next(r for r in cfg.rules if r.name == "x-ov")
    assert names(cfg.suppressed_by(rule)) == ["geral-mensal", "financas-mensal"]
    noop = config(BASE + "  - {name: sem-efeito, applies_to: 'user:x@c.l', models: [outro], period: weekly, max_tokens: 5, mode: override}\n")
    assert noop.suppressed_by(next(r for r in noop.rules if r.name == "sem-efeito")) == []


def test_invalid_mode_is_rejected():
    try:
        config("  - {name: a, applies_to: all_users, models: external, period: monthly, max_tokens: 1, mode: substituir}\n")
    except qc.QuotaPolicyError as err:
        assert "mode" in str(err)
    else:
        raise AssertionError("mode inválido")


# --- períodos ----------------------------------------------------------------------------------------------------------

def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def test_period_end_daily_weekly_monthly():
    now = utc(2026, 12, 17, 15, 30)                          # quinta-feira, 12:30 em São Paulo
    local = lambda dt: dt.astimezone(SP)                     # noqa: E731
    assert local(qc.period_end("daily", now)).isoformat() == "2026-12-18T00:00:00-03:00"
    assert local(qc.period_end("weekly", now)).isoformat() == "2026-12-21T00:00:00-03:00"          # próxima segunda
    assert local(qc.period_end("monthly", now)).isoformat() == "2027-01-01T00:00:00-03:00"          # vira o ano
    assert local(qc.period_start("monthly", now)).isoformat() == "2026-12-01T00:00:00-03:00"


def test_period_end_boundaries_and_consistency_with_start():
    assert qc.period_end("monthly", utc(2026, 2, 28, 12)).astimezone(SP).isoformat() == "2026-03-01T00:00:00-03:00"
    assert qc.period_end("monthly", utc(2028, 2, 29, 12)).astimezone(SP).isoformat() == "2028-03-01T00:00:00-03:00"      # bissexto
    assert qc.period_end("weekly", utc(2026, 12, 21, 3, 0)).astimezone(SP).isoformat() == "2026-12-28T00:00:00-03:00"    # segunda 00:00 local já é a nova semana
    for period in qc.PERIODS:
        now = utc(2026, 7, 9, 2, 59)                          # 23:59 do dia 8 em São Paulo
        start, end = qc.period_start(period, now), qc.period_end(period, now)
        assert start <= now < end, period
        assert qc.period_start(period, end) == end            # o fim de um período é o início do seguinte


def test_period_end_across_daylight_saving_uses_calendar_days():
    ny = ZoneInfo("America/New_York")
    end = qc.period_end("daily", utc(2026, 3, 8, 12), ny)     # 8/3/2026: começa o horário de verão em Nova York (dia de 23 h)
    assert end.astimezone(ny).isoformat() == "2026-03-09T00:00:00-04:00"


# --- status ---------------------------------------------------------------------------------------------------------------

NOW = utc(2026, 12, 17, 15, 30)


def test_rule_status_numbers():
    cfg = config("  - {name: r, applies_to: all_users, models: [gemini], period: monthly, max_tokens: 1000, max_cost_usd: 10}\n")
    st = qc.rule_status(cfg.rules[0], 250, 8.0, NOW)
    assert st["remaining_tokens"] == 750 and st["tokens_pct"] == 25.0 and st["cost_pct"] == 80.0 and st["pct"] == 80.0
    assert st["remaining_cost_usd"] == 2.0 and st["exceeded"] is False and st["resets_at"].startswith("2027-01-01T03:00")
    over = qc.rule_status(cfg.rules[0], 1500, 1.0, NOW)
    assert over["exceeded"] is True and over["remaining_tokens"] == 0 and over["tokens_pct"] == 100.0


def test_rule_status_only_tokens_only_cost_and_zero_limit():
    cfg = config("  - {name: t, applies_to: all_users, models: [gemini], period: daily, max_tokens: 100}\n"
                 "  - {name: c, applies_to: all_users, models: [gemini], period: daily, max_cost_usd: 1}\n"
                 "  - {name: z, applies_to: all_users, models: [gemini], period: daily, max_tokens: 0, action: BLOCK}\n")
    t, c, z = (qc.rule_status(r, 10, 0.5, NOW) for r in cfg.rules)
    assert t["max_cost_usd"] is None and t["cost_pct"] is None and t["pct"] == 10.0
    assert c["max_tokens"] is None and c["tokens_pct"] is None and c["pct"] == 50.0
    assert z["exceeded"] is True and z["pct"] == 100.0 and z["action"] == "BLOCK"


def test_rule_status_default_actions_follow_the_hook_priority():
    cfg = config("  - {name: r, applies_to: all_users, models: [gemini], period: daily, max_tokens: 10, max_cost_usd: 1}\n")
    defaults = {"tokens": "BLOCK", "cost": "LOCAL_FALLBACK"}
    assert qc.rule_status(cfg.rules[0], 50, 0.0, NOW, defaults)["action"] == "BLOCK"             # estourou tokens
    assert qc.rule_status(cfg.rules[0], 1, 5.0, NOW, defaults)["action"] == "LOCAL_FALLBACK"     # estourou custo


def test_status_for_applies_precedence_scope_and_unlimited_models():
    cfg = config(BASE + "  - {name: bruno-ov, applies_to: 'user:bruno@c.l', models: [gemini], period: monthly, max_tokens: 900000, mode: override}\n")
    calls = []

    def usage(rule, start, end, scope):
        calls.append((rule.name, scope))
        return (1000, 0.5)

    result = qc.status_for(cfg, "bruno@c.l", ("FINANCE",), ["gemini", "local-ai"], usage, NOW)
    assert result["local-ai"] == []                                                             # ilimitado: sem regras
    assert sorted(s["rule"] for s in result["gemini"]) == ["bruno-ov", "empresa", "geral-diaria"]
    assert ("empresa", None) in calls and ("bruno-ov", "bruno@c.l") in calls                    # global soma todos; as demais, o usuário
    assert all(s["period"] in qc.PERIODS and s["resets_at"] > s["starts_at"] for s in result["gemini"])


def test_shipped_quotas_policy_parses_and_keeps_additive_behavior():
    cfg = qc.parse_quotas(yaml.safe_load(open("/app/policies/quotas.yaml").read()))
    assert all(r.mode == "add" for r in cfg.rules)
    got = names(cfg.applicable("ana@c.l", ("DEVELOPER",), "gemini"))
    assert got == ["externo-mensal-por-usuario", "gemini-mensal-por-usuario", "externo-mensal-empresa"]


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
