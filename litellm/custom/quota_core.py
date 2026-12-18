"""Núcleo das cotas (puro, sem LiteLLM nem banco): regras, validação, períodos, precedência e status.

Usado por TRÊS consumidores, para que os números nunca divirjam:
- custom/quota_policy.py (o hook que bloqueia/redireciona no gateway);
- usage-portal ("Meu consumo": quanto o usuário usou e quanto resta);
- litellm/tools (validate-policies, explain, quotas.sh).
Por isso este módulo só depende da biblioteca padrão e do PyYAML-free parse de estruturas já carregadas.
Carregado pelo caminho do arquivo (sem registro em sys.modules): sem `from __future__ import annotations`.

Precedência (opt-in por regra). Cada regra tem `mode`:
- add (padrão): soma-se às demais; vale a mais restritiva (comportamento original);
- override: SUBSTITUI, para o mesmo modelo e o mesmo período, as regras de especificidade MENOR
  (usuário > grupo > all_users). `global` (teto da empresa) nunca é substituída nem substitui.
  Regras override do mesmo nível convivem (somam-se). A regra substituída some inteira, inclusive o
  limite em US$: quem usa override deve repetir os limites que quer manter.
"""

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

QUOTA_TZ = ZoneInfo(os.environ.get("QUOTA_TIMEZONE", "America/Sao_Paulo"))
ACTIONS = ("LOCAL_FALLBACK", "BLOCK")
PERIODS = ("daily", "weekly", "monthly")
MODES = ("add", "override")
SPECIFICITY = {"user": 3, "group": 2, "all_users": 1, "global": 0}


class QuotaPolicyError(ValueError):
    """Política de cotas ausente ou estruturalmente inválida."""


@dataclass(frozen=True)
class Rule:
    name: str
    target_kind: str            # user | group | all_users | global
    target_value: str | None    # e-mail (minúsculo) ou nome do grupo
    models: frozenset | None    # None = todos os externos (não ilimitados)
    period: str
    max_tokens: int | None
    max_cost_usd: float | None
    action: str | None
    mode: str = "add"           # add | override

    def covers(self, model: str) -> bool:
        return self.models is None or model in self.models

    def targets(self, user: str, groups: tuple) -> bool:
        if self.target_kind in ("all_users", "global"):
            return True
        if self.target_kind == "user":
            return self.target_value == user
        return self.target_value in groups

    @property
    def specificity(self) -> int:
        return SPECIFICITY[self.target_kind]

    @property
    def label(self) -> str:
        """applies_to como escrito na política."""
        return self.target_kind if self.target_value is None else f"{self.target_kind}:{self.target_value}"


def _overlap(a: Rule, b: Rule) -> bool:
    """As regras podem valer para o mesmo modelo?"""
    return a.models is None or b.models is None or bool(a.models & b.models)


def _suppresses(over: Rule, other: Rule) -> bool:
    return (over.mode == "override" and over.target_kind != "global" and other.target_kind != "global"
            and over.period == other.period and over.specificity > other.specificity and _overlap(over, other))


@dataclass(frozen=True)
class QuotaConfig:
    fallback_model: str
    unlimited_models: frozenset
    rules: tuple

    def applicable(self, user: str, groups: tuple, model: str) -> list:
        """Regras que valem para (usuário, modelo), já com a precedência `override` aplicada."""
        if model in self.unlimited_models:
            return []
        candidates = [r for r in self.rules if r.covers(model) and r.targets(user, groups)]
        overrides = [r for r in candidates if r.mode == "override" and r.target_kind != "global"]
        return [r for r in candidates if not any(_suppresses(o, r) for o in overrides)]

    def suppressed_by(self, rule: Rule) -> list:
        """Regras (de qualquer alvo) que esta regra `override` substitui quando ambas se aplicam ao mesmo usuário."""
        return [r for r in self.rules if r is not rule and _suppresses(rule, r)]


def _limit(value, name: str, kind):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise QuotaPolicyError(f"regra {name!r}: limite inválido {value!r}")
    return kind(value)


def parse_quotas(raw: object) -> QuotaConfig:
    """Valida a política; qualquer violação gera QuotaPolicyError."""
    if not isinstance(raw, dict):
        raise QuotaPolicyError("a política deve ser um mapeamento YAML")
    if raw.get("version") != 1:
        raise QuotaPolicyError(f"versão de política não suportada: {raw.get('version')!r}")
    fallback = raw.get("fallback_model")
    if not isinstance(fallback, str) or not fallback:
        raise QuotaPolicyError("'fallback_model' é obrigatório")
    unlimited = raw.get("unlimited_models")
    if not isinstance(unlimited, list) or not all(isinstance(m, str) and m for m in unlimited):
        raise QuotaPolicyError("'unlimited_models' deve ser uma lista de nomes")
    if fallback not in unlimited:
        raise QuotaPolicyError("'fallback_model' deve estar em 'unlimited_models' (evita redirecionamento em cadeia)")
    rules_raw = raw.get("rules")
    if not isinstance(rules_raw, list):
        raise QuotaPolicyError("'rules' deve ser uma lista")

    rules, names = [], set()
    for item in rules_raw:
        if not isinstance(item, dict):
            raise QuotaPolicyError("cada regra deve ser um mapeamento")
        name = item.get("name")
        if not isinstance(name, str) or not name or name in names:
            raise QuotaPolicyError(f"regra sem 'name' ou com nome repetido: {name!r}")
        names.add(name)

        target = item.get("applies_to")
        if target in ("all_users", "global"):
            kind, value = target, None
        elif isinstance(target, str) and target.startswith(("user:", "group:")) and target.split(":", 1)[1].strip():
            kind, value = target.split(":", 1)
            value = value.strip().lower() if kind == "user" else value.strip()
        else:
            raise QuotaPolicyError(f"regra {name!r}: 'applies_to' inválido {target!r}")

        models = item.get("models")
        if models == "external":
            models_set = None
        elif isinstance(models, list) and models and all(isinstance(m, str) and m for m in models):
            if set(models) & set(unlimited):
                raise QuotaPolicyError(f"regra {name!r}: modelos ilimitados não podem ter cota")
            models_set = frozenset(models)
        else:
            raise QuotaPolicyError(f"regra {name!r}: 'models' deve ser uma lista ou 'external'")

        period = item.get("period")
        if period not in PERIODS:
            raise QuotaPolicyError(f"regra {name!r}: 'period' deve ser um de {PERIODS}")
        max_tokens = _limit(item.get("max_tokens"), name, int)
        max_cost = _limit(item.get("max_cost_usd"), name, float)
        if max_tokens is None and max_cost is None:
            raise QuotaPolicyError(f"regra {name!r}: informe 'max_tokens' e/ou 'max_cost_usd'")
        action = item.get("action")
        if action is not None and action not in ACTIONS:
            raise QuotaPolicyError(f"regra {name!r}: 'action' deve ser um de {ACTIONS}")
        mode = item.get("mode", "add")
        if mode not in MODES:
            raise QuotaPolicyError(f"regra {name!r}: 'mode' deve ser um de {MODES}")
        if mode == "override" and kind == "global":
            raise QuotaPolicyError(f"regra {name!r}: 'global' é o teto da empresa e não pode ter mode: override")

        rules.append(Rule(name, kind, value, models_set, period, max_tokens, max_cost, action, mode))
    return QuotaConfig(fallback, frozenset(unlimited), tuple(rules))


# --- períodos ------------------------------------------------------------------------------------------------------

def _midnight(day, tz) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(timezone.utc)


def period_start(period: str, now: datetime, tz: ZoneInfo = QUOTA_TZ) -> datetime:
    """Início (UTC) do período de calendário corrente no fuso `tz`."""
    local = now.astimezone(tz)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "weekly":
        start -= timedelta(days=start.weekday())
    elif period == "monthly":
        start = start.replace(day=1)
    return start.astimezone(timezone.utc)


def period_end(period: str, now: datetime, tz: ZoneInfo = QUOTA_TZ) -> datetime:
    """Início (UTC) do PRÓXIMO período: quando a cota é renovada. Aritmética em datas do fuso (sem erro de horário de verão)."""
    day = now.astimezone(tz).date()
    if period == "daily":
        nxt = day + timedelta(days=1)
    elif period == "weekly":
        nxt = day - timedelta(days=day.weekday()) + timedelta(days=7)
    else:
        nxt = (day.replace(day=1) + timedelta(days=32)).replace(day=1)
    return _midnight(nxt, tz)


# --- status (consumido pelo portal "Meu consumo" e pelo explain) ---------------------------------------------------------

def _pct(used, limit):
    if limit is None:
        return None
    return 100.0 if limit == 0 else min(100.0, 100.0 * used / limit)


def rule_status(rule: Rule, tokens: int, cost: float, now: datetime, default_actions: dict | None = None) -> dict:
    """Situação de uma regra: limites, uso, o que resta, percentual, renovação e a ação ao exceder."""
    default_actions = default_actions or {}
    tokens_pct, cost_pct = _pct(tokens, rule.max_tokens), _pct(cost, rule.max_cost_usd)
    token_hit = rule.max_tokens is not None and tokens >= rule.max_tokens
    cost_hit = rule.max_cost_usd is not None and cost >= rule.max_cost_usd
    # Mesma prioridade do hook: tokens antes de custo.
    action = rule.action or (default_actions.get("tokens") if token_hit else default_actions.get("cost")) \
        or default_actions.get("tokens") or "LOCAL_FALLBACK"
    return {
        "rule": rule.name, "target": rule.label, "mode": rule.mode, "period": rule.period,
        "starts_at": period_start(rule.period, now).isoformat(), "resets_at": period_end(rule.period, now).isoformat(),
        "max_tokens": rule.max_tokens, "used_tokens": tokens,
        "remaining_tokens": None if rule.max_tokens is None else max(0, rule.max_tokens - tokens), "tokens_pct": tokens_pct,
        "max_cost_usd": rule.max_cost_usd, "used_cost_usd": cost,
        "remaining_cost_usd": None if rule.max_cost_usd is None else max(0.0, rule.max_cost_usd - cost), "cost_pct": cost_pct,
        "pct": max([p for p in (tokens_pct, cost_pct) if p is not None], default=0.0),
        "exceeded": token_hit or cost_hit, "action": action,
    }


def status_for(config: QuotaConfig, user: str, groups: tuple, models, usage_of, now: datetime | None = None,
               default_actions: dict | None = None) -> dict:
    """modelo → lista de status das regras efetivas para esse usuário (precedência já aplicada).

    usage_of(rule, start, end, user_scope) → (tokens, custo): quem chama decide de onde vem o consumo
    (banco, memória...). user_scope é None nas regras `global` (soma de todos) e o e-mail nas demais.
    Modelos ilimitados aparecem com lista vazia ("sem limite")."""
    now = now or datetime.now(timezone.utc)
    result = {}
    for model in models:
        rows = []
        for rule in config.applicable(user, tuple(groups), model):
            start, end = period_start(rule.period, now), period_end(rule.period, now)
            tokens, cost = usage_of(rule, start, end, None if rule.target_kind == "global" else user)
            rows.append(rule_status(rule, tokens, cost, now, default_actions))
        result[model] = rows
    return result
