"""policyctl explain: por que este usuário recebeu esta decisão?

Executa uma requisição SIMULADA pela mesma cadeia de hooks do gateway (acesso → segurança → auto → cota),
usando as classes REAIS de litellm/custom com as políticas de uma pasta (a atual ou uma candidata). A
decisão é, portanto, a que o gateway tomaria: não há uma segunda implementação das regras para divergir.

O que a simulação NÃO faz: não chama o Gemini nem grava nada (sem registro de uso, trace ou log do texto).
- Presidio: consultado (a menos que --no-presidio);
- classificador semântico (IA Local): só com --semantic;
- consumo de cota: zero, a menos que --quota (aí lê o consumo real em LiteLLM_SpendLogs, só leitura).
"""

import asyncio
import json
import os
from types import SimpleNamespace

import policylib

LEVEL_ORDER = ("PUBLIC", "INTERNAL", "CONFIDENTIAL", "RESTRICTED")


# --- substitutos de dependências externas ------------------------------------------------------------------

class NoPresidio:
    async def analyze(self, settings, text):
        return []


class NoSemantic:
    """Classificador semântico não consultado (sem --semantic)."""

    async def classify(self, settings, texts):
        return [], None


class ZeroUsage:
    """Consumo zero (sem --quota)."""

    async def total(self, start, end, user, models, excluded):
        return 0, 0.0


class PsycopgUsage:
    """Consumo real em LiteLLM_SpendLogs (mesma consulta do hook), somente leitura."""

    def __init__(self, database_url: str):
        self.database_url = database_url

    async def total(self, start, end, user, models, excluded):
        return self.query(start, end, user, models, excluded)

    def query(self, start, end, user, models, excluded):
        import psycopg

        args = [start.replace(tzinfo=None), end.replace(tzinfo=None)]
        where = ["status = 'success'", '"startTime" >= %s', '"startTime" < %s']
        if user is not None:
            args.append(user)
            where.append("lower(end_user) = %s")
        if models is not None:
            args.extend(sorted(models))
            where.append("model_group IN (" + ", ".join(["%s"] * len(models)) + ")")
        for m in sorted(excluded):
            args.append(m)
            where.append("model_group <> %s")
        sql = ('SELECT COALESCE(SUM(total_tokens), 0)::bigint, COALESCE(SUM(spend), 0)::float '
               'FROM "LiteLLM_SpendLogs" WHERE ' + " AND ".join(where))
        with psycopg.connect(self.database_url, connect_timeout=8) as conn:
            row = conn.execute(sql, args).fetchone()
        return int(row[0] or 0), float(row[1] or 0.0)


# --- detalhe das regras de segurança que dispararam --------------------------------------------------------------

def match_details(config, text: str) -> dict:
    """regra → trecho encontrado (para --show-match). Só nomes de regra no modo normal."""
    sr = policylib.hook_module("security_router")
    found = {}
    for name, level, compiled, validator in config.regex_rules:
        check = sr.VALIDATOR_FUNCS.get(validator)
        for match in compiled.finditer(text):
            if check is None or check(match.group(0)):
                found[f"regex:{name}"] = match.group(0)
                break
    normalized = sr.normalize(text)
    for reason, level, compiled in config.term_rules:
        m = compiled.search(normalized)
        if m:
            found[reason] = normalized[m.start():m.end()]
    return found


def mask(snippet: str, keep: int = 3) -> str:
    snippet = snippet.replace("\n", " ")
    return snippet if len(snippet) <= 12 else snippet[:keep] + "…" + f"({len(snippet)} caracteres)"


# --- a simulação -------------------------------------------------------------------------------------------------

def _user_key(email):
    return SimpleNamespace(end_user_id=email, user_role=None)


def _meta(data):
    return (data.get("metadata") or {}).get("spend_logs_metadata") or {}


def build_chain(policy_dir: str, presidio=None, semantic=None, usage=None):
    """Instancia os hooks reais, com as políticas de `policy_dir`, na ordem do config.yaml."""
    ma, sr = policylib.hook_module("model_access"), policylib.hook_module("security_router")
    mr, qp = policylib.hook_module("model_router"), policylib.hook_module("quota_policy")
    path = lambda key: os.path.join(policy_dir, policylib.POLICY_FILES[key])   # noqa: E731
    access_store = ma.PolicyStore(path("model-access"))
    access = ma.ModelAccessControl(access_store)
    security = sr.SecurityRouter(sr.PolicyStore(path("security")), access_store,
                                 classifier=sr.Classifier(presidio or sr.PresidioClient()),
                                 semantic=semantic or sr.LocalAiSecurityClassifier())
    quota = qp.QuotaPolicy(qp.QuotaStore(path("quotas")), access_store, db=usage or ZeroUsage(), memory=qp.MemoryUsage())
    router = mr.ModelRouter(mr.PolicyStore(path("routing")), access_store, quota_lookup=lambda: quota)
    return [("acesso", access), ("segurança", security), ("auto", router), ("cota", quota)], access_store


async def simulate(policy_dir: str, user: str, model: str, text: str, *, presidio=True, semantic=False, quota=False,
                   database_url: str | None = None, show_match: bool = False, usage=None) -> dict:
    """Roda a cadeia de hooks e devolve a decisão estruturada."""
    um = policylib.hook_module("user_messages")
    if usage is None:
        usage = PsycopgUsage(database_url or os.environ["DATABASE_URL"]) if quota else ZeroUsage()
    stages, access_store = build_chain(policy_dir, None if presidio else NoPresidio(), None if semantic else NoSemantic(), usage)

    user = user.strip().lower()
    access = access_store.get()
    groups = list(access.groups_for(user)) if access is not None else []
    data = {"model": model, "messages": [{"role": "user", "content": text}], "metadata": {}}
    key = _user_key(user)
    result = {"user": user, "groups": groups, "requested_model": model,
              "allowed_models": sorted(access.allowed_models(user)) if access is not None else [],
              "stages": [], "notes": []}
    if not presidio:
        result["notes"].append("Presidio não consultado (--no-presidio): CPF/CNPJ e regras próprias valem; e-mail e cartão podem passar")
    if not semantic:
        result["notes"].append("classificador semântico não consultado (sem --semantic): em produção ele pode tornar a decisão mais restritiva")
    if not quota:
        result["notes"].append("consumo de cota considerado zero (sem --quota)")

    final = None
    for name, hook in stages:
        before = data.get("model")
        try:
            data = await hook.async_pre_call_hook(key, None, data, "completion")
        except Exception as exc:  # HTTPException dos hooks
            status = getattr(exc, "status_code", 500)
            detail = getattr(exc, "detail", {}) if isinstance(getattr(exc, "detail", None), dict) else {"error": str(exc)}
            result["stages"].append({"stage": name, "outcome": "bloqueou", "model": before, "code": detail.get("code"),
                                     "reason": detail.get("reason")})
            final = {"status": status, "code": detail.get("code"), "message": detail.get("error"),
                     "effective_model": None, "blocked_by": name}
            break
        after = data.get("model")
        outcome = "redirecionou" if after != before else "passou"
        result["stages"].append({"stage": name, "outcome": outcome, "model": after, **({"from": before} if after != before else {})})
    meta = _meta(data)
    if final is None:
        final = {"status": 200, "code": None, "message": None, "effective_model": data.get("model"), "blocked_by": None}
    result["final"] = final

    # Detalhes de cada decisão, a partir dos metadados que os hooks gravam (os mesmos do registro de auditoria).
    security = {k: meta.get(k) for k in ("classification", "confidence", "external_allowed", "security_reasons") if k in meta}
    if security:
        result["security"] = security
        if show_match:
            sr = policylib.hook_module("security_router")
            config = sr.PolicyStore(os.path.join(policy_dir, policylib.POLICY_FILES["security"])).get()
            if config is not None:
                result["security"]["matches"] = {k: mask(v) for k, v in match_details(config, text).items()}
    if meta.get("auto_decision"):
        result["auto"] = meta["auto_decision"]
    result["routing_reason"] = meta.get("routing_reason")
    result["quota_rule"] = meta.get("quota_rule")
    if quota:
        result["quota_status"] = quota_status(policy_dir, user, groups, [model, meta.get("effective_model")], usage)
    if final["status"] == 200 and meta.get("routing_reason") in um.NOTICE_KEYS and meta.get("requested_model") != meta.get("effective_model"):
        result["user_notice"] = um.notice_text({"metadata": {"spend_logs_metadata": meta}})
    return result


def run_simulation(*args, **kwargs) -> dict:
    return asyncio.run(simulate(*args, **kwargs))


def quota_status(policy_dir, user, groups, models, usage) -> dict:
    """modelo → situação das regras EFETIVAS (com a precedência override) e o consumo real do período."""
    qp = policylib.hook_module("quota_policy")
    config = qp.QuotaStore(os.path.join(policy_dir, policylib.POLICY_FILES["quotas"])).get()
    if config is None:
        return {}

    def usage_of(rule, start, end, scope):
        excluded = config.unlimited_models if rule.models is None else frozenset()
        return usage.query(start, end, scope, rule.models, excluded)

    wanted = sorted({m for m in models if m})
    status = qp.status_for(config, user, tuple(groups), wanted, usage_of,
                           default_actions={"tokens": qp.TOKEN_QUOTA_ACTION, "cost": qp.BUDGET_ACTION})
    return {m: (rows or "ilimitado") for m, rows in status.items()}


def _fmt_rule(s: dict) -> str:
    parts = []
    if s["max_tokens"] is not None:
        parts.append(f"{s['used_tokens']:,}/{s['max_tokens']:,} tokens ({s['tokens_pct']:.0f}%)".replace(",", "."))
    if s["max_cost_usd"] is not None:
        parts.append(f"US$ {s['used_cost_usd']:.2f}/{s['max_cost_usd']:.2f} ({s['cost_pct']:.0f}%)")
    mark = "✘ ESGOTADA" if s["exceeded"] else "ok"
    renew = s["resets_at"][:10]
    return (f"{s['rule']} [{s['target']}, {s['mode']}, {s['period']}]: " + " · ".join(parts)
            + f" · renova em {renew} · {mark}" + (f" → {s['action']}" if s["exceeded"] else ""))


# --- apresentação ------------------------------------------------------------------------------------------------------

def render(result: dict) -> str:
    out = []
    groups = ", ".join(result["groups"]) or "(nenhum: grupo padrão)"
    out.append(f"Usuário:        {result['user']}   grupos: {groups}")
    out.append(f"Modelos do usuário: {', '.join(result['allowed_models']) or '(nenhum)'}")
    out.append(f"Modelo pedido:  {result['requested_model']}")
    out.append("")
    out.append("Passos (mesma ordem do gateway):")
    for i, s in enumerate(result["stages"], 1):
        mark = {"passou": "✔", "redirecionou": "↪", "bloqueou": "✘"}[s["outcome"]]
        extra = ""
        if s["outcome"] == "redirecionou":
            extra = f" ({s['from']} → {s['model']})"
        elif s["outcome"] == "bloqueou":
            extra = f" ({s.get('code')}{', ' + s['reason'] if s.get('reason') else ''})"
        out.append(f"  {i}. {mark} {s['stage']:<9} {s['outcome']}{extra}")
    sec = result.get("security")
    if sec:
        out.append("")
        out.append(f"Segurança:      classificação {sec.get('classification')}"
                   f" · confiança {sec.get('confidence')} · pode sair da empresa: {'sim' if sec.get('external_allowed') else 'não'}")
        reasons = sec.get("security_reasons") or []
        out.append(f"                regras: {', '.join(reasons) if reasons else '(nenhuma)'}")
        for rule, snippet in (sec.get("matches") or {}).items():
            out.append(f"                  {rule} → {snippet!r}")
    auto = result.get("auto")
    if auto:
        out.append("")
        out.append(f"Auto:           faixa {auto.get('tier')} · pontos {auto.get('score')} · sinais: {', '.join(auto.get('signals') or []) or '(nenhum)'}"
                   f" · qualidade mínima {auto.get('min_quality')}")
        out.append(f"                excluídos: {', '.join(f'{m}:{r}' for m, r in (auto.get('excluded') or {}).items()) or '(nenhum)'}"
                   f" · regra {auto.get('rule')} → {auto.get('chosen')}")
    for model, rows in (result.get("quota_status") or {}).items():
        out.append("")
        out.append(f"Cota de {model} (consumo real, regras efetivas):")
        if rows == "ilimitado":
            out.append("                sem limite (modelo ilimitado ou sem regra aplicável)")
        else:
            for s in rows:
                out.append("                " + _fmt_rule(s))
    if result.get("quota_rule") or result.get("routing_reason") in ("TOKEN_QUOTA_EXCEEDED", "BUDGET_EXCEEDED", "QUOTA_CHECK_UNAVAILABLE"):
        out.append("")
        out.append(f"Cota:           {result.get('routing_reason')} · regra {result.get('quota_rule') or '-'}")
    out.append("")
    final = result["final"]
    if final["status"] == 200:
        out.append(f"RESULTADO: atendido por {final['effective_model']}  (motivo do roteamento: {result.get('routing_reason') or 'DIRECT'})")
        if result.get("user_notice"):
            out.append(f"Aviso ao usuário: {result['user_notice']}")
    else:
        out.append(f"RESULTADO: BLOQUEADO por {final['blocked_by']} — HTTP {final['status']} {final['code']}")
        out.append(f"Mensagem ao usuário: {final['message']}")
    for note in result["notes"]:
        out.append(f"nota: {note}")
    return "\n".join(out)


def to_json(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)
