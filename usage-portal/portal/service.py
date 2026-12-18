"""Monta o que a página "Meu consumo" mostra: para cada modelo que o usuário pode usar, os limites EFETIVOS
(a precedência `override` já aplicada, pelo mesmo núcleo do gateway), quanto foi usado no período, o que resta,
quando renova e o que acontece ao esgotar; mais as últimas chamadas do próprio usuário (só metadados).

Nunca inclui conteúdo de conversas. A regra GLOBAL (teto da empresa) vai só como percentual: os totais da
empresa e de outros usuários não são mostrados.
"""

import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.environ.get("QUOTA_TIMEZONE", "America/Sao_Paulo"))
AUTO_MODEL = os.environ.get("AUTO_MODEL", "auto")
LOCAL_MODEL_LABELS = {"local-ai": "IA Local"}
WARN_AT = 80.0
EVENTS_LIMIT = 50
EVENTS_DAYS = 30

PERIOD_TEXT = {"daily": "por dia", "weekly": "por semana", "monthly": "por mês"}
ACTION_TEXT = {
    "LOCAL_FALLBACK": "As próximas respostas passam a vir da IA Local, sem custo e sem limite.",
    "BLOCK": "As próximas mensagens neste modelo são recusadas até a cota renovar.",
}
REASON_TEXT = {
    "": "", "DIRECT": "normal", "AUTO": "modo automático escolheu o modelo",
    "SECURITY_POLICY": "redirecionada pela política de segurança",
    "TOKEN_QUOTA_EXCEEDED": "cota de tokens esgotada",
    "BUDGET_EXCEEDED": "limite de custo atingido",
    "QUOTA_CHECK_UNAVAILABLE": "cota não pôde ser conferida",
    "MODEL_ACCESS_DENIED": "modelo não liberado",
}


def fmt_dt(value, with_time: bool = True) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(TZ).strftime("%d/%m/%Y %H:%M" if with_time else "%d/%m/%Y")


def model_label(model: str) -> str:
    return f"{LOCAL_MODEL_LABELS[model]} ({model})" if model in LOCAL_MODEL_LABELS else model


def _scope(target: str) -> str:
    if target.startswith("user:"):
        return "Sua cota pessoal"
    if target.startswith("group:"):
        return f"Cota do grupo {target.split(':', 1)[1]}"
    if target == "global":
        return "Limite da empresa"
    return "Cota padrão"


def _level(status: dict) -> str:
    if status["exceeded"]:
        return "exceeded"
    return "warn" if status["pct"] >= WARN_AT else "ok"


def rule_view(status: dict) -> dict:
    company = status["target"] == "global"
    view = {
        "scope": _scope(status["target"]), "period": PERIOD_TEXT[status["period"]], "override": status["mode"] == "override",
        "pct": round(status["pct"]), "level": _level(status), "company": company,
        "resets_at": fmt_dt(status["resets_at"], with_time=False), "what_happens": ACTION_TEXT.get(status["action"], ""),
        "exceeded": status["exceeded"], "tokens": None, "cost": None,
    }
    if company:
        return view                       # só o percentual; sem totais da empresa
    if status["max_tokens"] is not None:
        view["tokens"] = {"used": status["used_tokens"], "limit": status["max_tokens"], "remaining": status["remaining_tokens"],
                          "pct": round(status["tokens_pct"])}
    if status["max_cost_usd"] is not None:
        view["cost"] = {"used": status["used_cost_usd"], "limit": status["max_cost_usd"], "remaining": status["remaining_cost_usd"],
                        "pct": round(status["cost_pct"])}
    return view


def event_view(row: dict) -> dict:
    requested = row.get("requested_model") or row.get("model_group") or ""
    effective = row.get("effective_model") or row.get("model_group") or ""
    return {
        "when": fmt_dt(row["started_at"]), "requested": requested, "effective": effective,
        "redirected": bool(requested and effective and requested != effective),
        "reason": REASON_TEXT.get(row.get("routing_reason") or "", row.get("routing_reason") or ""),
        "tokens": row.get("total_tokens") or 0, "ok": (row.get("status") or "") == "success",
    }


async def build_summary(email: str, access, quotas, store, core, now: datetime | None = None,
                        default_actions: dict | None = None) -> dict:
    """access/quotas podem ser None (política indisponível): a página avisa em vez de inventar limites."""
    now = now or datetime.now(timezone.utc)
    email = email.strip().lower()
    summary = {"email": email, "groups": [], "models": [], "limits_available": quotas is not None and access is not None,
               "generated_at": fmt_dt(now), "events": [], "window_days": EVENTS_DAYS}
    if access is not None:
        groups = tuple(access.groups_for(email))
        summary["groups"] = list(groups)
        models = sorted(access.allowed_models(email) - {AUTO_MODEL}, key=lambda m: (m not in LOCAL_MODEL_LABELS, m))
        if quotas is not None:
            usage = {}
            for model in models:                      # busca o consumo de cada regra efetiva uma única vez
                for rule in quotas.applicable(email, groups, model):
                    if rule.name not in usage:
                        start, end = core.period_start(rule.period, now), core.period_end(rule.period, now)
                        scope = None if rule.target_kind == "global" else email
                        excluded = quotas.unlimited_models if rule.models is None else frozenset()
                        usage[rule.name] = await store.total(start, end, scope, rule.models, excluded)
            status = core.status_for(quotas, email, groups, models, lambda rule, s, e, sc: usage[rule.name], now, default_actions)
            for model in models:
                rows = [rule_view(s) for s in status[model]]
                rows.sort(key=lambda v: (v["company"], -v["pct"]))
                summary["models"].append({
                    "name": model, "label": model_label(model), "local": model in LOCAL_MODEL_LABELS,
                    "unlimited": model in quotas.unlimited_models, "rules": rows,
                })
        else:
            summary["models"] = [{"name": m, "label": model_label(m), "local": m in LOCAL_MODEL_LABELS, "unlimited": False, "rules": []}
                                 for m in models]
    rows = await store.events(email, now - timedelta(days=EVENTS_DAYS), EVENTS_LIMIT)
    summary["events"] = [event_view(r) for r in rows]
    return summary
