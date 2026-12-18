"""Testes unitários do portal "Meu consumo" (usage-portal/portal). LibreChat e banco são simulados; os limites
vêm do MESMO quota_core do gateway (montado em /app/shared).

Executados no container do portal, sem pytest:

    tests/run-unit.sh usage_portal
"""

import json
import logging
import os
import re
import sys
import tempfile
import traceback
import warnings
from datetime import datetime, timezone

import httpx

sys.path.insert(0, "/app")
os.environ.pop("USAGE_SESSION_SECRET", None)       # não criar o app de produção ao importar
warnings.filterwarnings("ignore", category=DeprecationWarning)
logging.disable(logging.CRITICAL)

from fastapi.testclient import TestClient  # noqa: E402

from portal import main, service  # noqa: E402
from portal.policy import FileStore, load_core, parse_access  # noqa: E402
from portal.session import SessionSigner  # noqa: E402
from portal.store import StoreUnavailable  # noqa: E402

CORE = load_core("/app/shared/quota_core.py")

ACCESS = """
version: 1
default_group: USER
groups:
  USER: {models: [auto, local-ai, gemini]}
  FINANCE: {models: [auto, local-ai, gemini]}
  SEM_EXTERNO: {models: [auto, local-ai]}
users:
  ana@corp.local: [USER]
  bruno@corp.local: [FINANCE]
  carla@corp.local: [SEM_EXTERNO]
"""
QUOTAS = """
version: 1
fallback_model: local-ai
unlimited_models: [local-ai]
rules:
  - {name: geral-mensal, applies_to: all_users, models: [gemini], period: monthly, max_tokens: 700000, max_cost_usd: 20}
  - {name: geral-diaria, applies_to: all_users, models: [gemini], period: daily, max_tokens: 50000, action: BLOCK}
  - {name: bruno-mais, applies_to: "user:bruno@corp.local", models: [gemini], period: monthly, max_tokens: 2000000, mode: override}
  - {name: empresa, applies_to: global, models: external, period: monthly, max_cost_usd: 200}
"""
PASSWORDS = {"ana@corp.local": "s1", "bruno@corp.local": "s2", "carla@corp.local": "s3"}
NOW = datetime(2026, 12, 17, 15, 30, tzinfo=timezone.utc)


def write(text):
    fd, path = tempfile.mkstemp(suffix=".yaml")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    return path


def event(user, minutes_ago=5, requested="gemini", effective="gemini", reason="DIRECT", tokens=100, status="success", **kw):
    when = datetime(2026, 12, 17, 15, 30, tzinfo=timezone.utc)
    return {"user": user, "started_at": when.replace(minute=30 - minutes_ago), "model_group": effective, "requested_model": requested,
            "effective_model": effective, "routing_reason": reason, "status": status, "prompt_tokens": 1,
            "completion_tokens": 1, "total_tokens": tokens, "spend": 0.0, **kw}


class FakeStore:
    """Consumo simulado; registra com que e-mail foi consultado (o portal só pode usar o da sessão)."""

    def __init__(self, events=None, usage=None, company=(5_000_000, 150.0), fail=False):
        self.all_events = events or []
        self.usage = usage or {}
        self.company = company
        self.fail = fail
        self.event_calls, self.total_calls = [], []

    async def events(self, user, since, limit=50):
        self.event_calls.append(user)
        if self.fail:
            raise StoreUnavailable("banco fora")
        return [{k: v for k, v in e.items() if k != "user"} for e in self.all_events if e["user"] == user][:limit]

    async def total(self, start, end, user, models, excluded):
        self.total_calls.append(user)
        if self.fail:
            raise StoreUnavailable("banco fora")
        return self.company if user is None else self.usage.get(user, (0, 0.0))

    async def ping(self):
        return not self.fail


def librechat(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/logout"):
        return httpx.Response(200)
    body = json.loads(request.content)
    if body["email"] == "limitado@corp.local":
        return httpx.Response(429, json={"message": "Too many login attempts"})
    if body["email"] == "fora@corp.local":
        raise httpx.ConnectError("sem rede")
    if PASSWORDS.get(body["email"]) == body["password"]:
        return httpx.Response(200, json={"token": "x", "user": {"email": body["email"]}})
    return httpx.Response(404, json={"message": "Email or password is incorrect"})


def make(store=None, quotas=QUOTAS, access=ACCESS):
    store = store or FakeStore()
    portal = main.Portal(
        FileStore(write(access), parse_access, "model-access") if access is not None else FileStore("/nao/existe.yaml", parse_access, "model-access"),
        FileStore(write(quotas), lambda raw: CORE.parse_quotas(raw), "quotas") if quotas is not None else FileStore("/nao/existe.yaml", lambda r: r, "quotas"),
        store, SessionSigner("x" * 40), CORE, "http://librechat:3080", transport=httpx.MockTransport(librechat),
        default_actions={"tokens": "LOCAL_FALLBACK", "cost": "LOCAL_FALLBACK"})
    return TestClient(main.create_app(portal), base_url="https://testserver"), store


def login(client, email):
    return client.post("/login", data={"email": email, "password": PASSWORDS.get(email, "errada")}, follow_redirects=False)


def page_for(email, store=None, **kw):
    client, store = make(store, **kw)
    assert login(client, email).status_code == 303
    r = client.get("/")
    return r, store, client


# --- login e sessão ---------------------------------------------------------------------------------------------------

def test_login_sets_a_secure_cookie_and_redirects_home():
    client, _ = make()
    r = login(client, "ana@corp.local")
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "usage_session=" in cookie and "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie


def test_login_failures_are_explained_and_set_no_cookie():
    client, _ = make()
    for email, password, status, fragment in (("ana@corp.local", "errada", 401, "inválidos"), ("", "x", 400, "Informe"),
                                              ("limitado@corp.local", "x", 429, "Muitas tentativas"),
                                              ("fora@corp.local", "x", 503, "indisponível")):
        r = client.post("/login", data={"email": email, "password": password}, follow_redirects=False)
        assert r.status_code == status and fragment in r.text and "set-cookie" not in r.headers, (email, r.status_code)


def test_home_requires_a_session():
    client, store = make()
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login" and store.event_calls == []
    assert client.get("/api/me").status_code == 401
    client.cookies.set("usage_session", "lixo.assinatura")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_logout_needs_csrf_and_revokes_the_session():
    client, _ = make()
    login(client, "ana@corp.local")
    cookie = client.cookies.get("usage_session")
    client.post("/logout", data={}, follow_redirects=False)                       # sem CSRF: não encerra
    assert client.get("/", follow_redirects=False).status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/").text).group(1)
    assert client.post("/logout", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    client.cookies.set("usage_session", cookie)                                   # cookie antigo já foi revogado
    assert client.get("/", follow_redirects=False).status_code == 303


def test_security_headers():
    r, _, _ = page_for("ana@corp.local")
    assert r.headers["cache-control"] == "no-store" and r.headers["x-frame-options"] == "DENY"
    assert "default-src 'none'" in r.headers["content-security-policy"] and "<script" not in r.text


# --- o conteúdo da página -----------------------------------------------------------------------------------------------

def test_shows_limits_usage_remaining_and_renewal_per_model():
    store = FakeStore(usage={"ana@corp.local": (412000, 3.1)})
    r, _, _ = page_for("ana@corp.local", store)
    assert r.status_code == 200
    text = re.sub(r"\s+", " ", r.text)
    assert "412.000 de 700.000 tokens (59%)" in text and "restam <strong>288.000</strong>" in text
    assert "US$ 3.10 de US$ 20.00 (16%)" in text and "restam <strong>US$ 16.90</strong>" in text
    assert re.search(r"Renova em \d{2}/\d{2}/\d{4}", text) and "Cota padrão" in text and "por mês" in text
    assert "Dentro do limite" in text and "<progress" in r.text


def test_local_ai_is_unlimited_and_auto_is_not_listed():
    r, _, _ = page_for("ana@corp.local")
    assert "IA Local (local-ai)" in r.text and "Sem limite" in r.text
    assert re.search(r"<h2>\s*auto", r.text) is None


def test_override_is_reflected_on_the_page():
    store = FakeStore(usage={"bruno@corp.local": (500000, 0.0)})
    r, _, _ = page_for("bruno@corp.local", store)
    text = re.sub(r"\s+", " ", r.text)
    assert "500.000 de 2.000.000 tokens (25%)" in text and "Sua cota pessoal" in text and "substitui a cota padrão" in text
    assert "700.000" not in text and "US$ 20.00" not in text                       # a regra geral mensal foi substituída
    assert "50.000" in text                                                       # a diária (outro período) continua valendo


def test_company_limit_is_shown_only_as_a_percentage():
    store = FakeStore(company=(5_000_000, 150.0))
    r, _, _ = page_for("ana@corp.local", store)
    text = re.sub(r"\s+", " ", r.text)
    assert "75% do limite da empresa usado" in text                               # 150 de 200
    assert "150" not in text.replace("150.0", "") or "US$ 150" not in text
    for secret in ("5.000.000", "US$ 150", "US$ 200", "200.00"):
        assert secret not in text, secret


def test_warning_and_exhausted_levels_explain_what_happens():
    store = FakeStore(usage={"ana@corp.local": (580000, 0.0)})                     # 83% do mensal
    text = re.sub(r"\s+", " ", page_for("ana@corp.local", store)[0].text)
    assert "Atenção: perto do limite" in text and "passam a vir da IA Local" in text
    store = FakeStore(usage={"ana@corp.local": (50000, 0.0)})                      # diária (BLOCK) esgotada
    text = re.sub(r"\s+", " ", page_for("ana@corp.local", store)[0].text)
    assert "Esgotada" in text and "recusadas até a cota renovar" in text


def test_user_without_external_models_sees_only_local_ai():
    r, _, _ = page_for("carla@corp.local")
    assert "IA Local" in r.text and "gemini" not in r.text


def test_unknown_user_gets_the_default_group():
    client, _ = make()
    PASSWORDS["novo@corp.local"] = "s9"
    try:
        login(client, "novo@corp.local")
        r = client.get("/")
        assert r.status_code == 200 and "gemini" in r.text and "USER" in r.text
    finally:
        PASSWORDS.pop("novo@corp.local")


# --- privacidade ---------------------------------------------------------------------------------------------------------

def test_only_the_session_users_data_is_requested_and_shown():
    store = FakeStore(events=[event("ana@corp.local", tokens=111, requested="gemini", effective="local-ai", reason="SECURITY_POLICY"),
                              event("bruno@corp.local", tokens=999999)])
    client, _ = make(store)
    login(client, "ana@corp.local")
    r = client.get("/?email=bruno@corp.local&user=bruno@corp.local")             # tentativa de ver outro usuário por parâmetro
    assert r.status_code == 200
    assert set(store.event_calls) == {"ana@corp.local"} and None in store.total_calls    # None = a regra global (soma, não é um usuário)
    assert {u for u in store.total_calls if u is not None} == {"ana@corp.local"}
    assert "999.999" not in r.text and "111" in r.text
    assert "gemini → <strong>local-ai</strong>" in r.text and "redirecionada pela política de segurança" in r.text


def test_events_page_shows_only_metadata_and_escapes_html():
    store = FakeStore(events=[event("ana@corp.local", requested="<script>alert(1)</script>", effective="<b>x</b>", status="failure")])
    r, _, _ = page_for("ana@corp.local", store)
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text and "&lt;b&gt;x&lt;/b&gt;" in r.text
    assert "não concluída" in r.text
    for forbidden in ("messages", "response", "prompt", "conteúdo da pergunta"):
        assert forbidden not in r.text.lower().replace("conteúdo das suas conversas não aparece", ""), forbidden


def test_api_me_has_the_same_numbers_as_the_page():
    store = FakeStore(usage={"ana@corp.local": (412000, 3.1)}, events=[event("ana@corp.local")])
    client, _ = make(store)
    login(client, "ana@corp.local")
    data = client.get("/api/me").json()
    assert data["email"] == "ana@corp.local" and data["limits_available"] is True and len(data["events"]) == 1
    gemini = next(m for m in data["models"] if m["name"] == "gemini")
    monthly = next(r for r in gemini["rules"] if r["period"] == "por mês" and not r["company"])
    assert monthly["tokens"] == {"used": 412000, "limit": 700000, "remaining": 288000, "pct": 59}
    company = next(r for r in gemini["rules"] if r["company"])
    assert company["tokens"] is None and company["cost"] is None and company["pct"] == 75        # sem totais da empresa
    assert next(m for m in data["models"] if m["name"] == "local-ai")["unlimited"] is True


# --- falhas ---------------------------------------------------------------------------------------------------------------------

def test_database_failure_is_a_clear_503_without_numbers():
    client, _ = make(FakeStore(fail=True))
    login(client, "ana@corp.local")
    r = client.get("/")
    assert r.status_code == 503 and "indisponível agora" in r.text and "Traceback" not in r.text and "banco fora" not in r.text
    r = client.get("/api/me")
    assert r.status_code == 503 and "indisponível" in r.json()["error"]
    assert client.get("/health").status_code == 503


def test_unavailable_quota_policy_does_not_invent_limits():
    r, _, _ = page_for("ana@corp.local", quotas=None)
    assert r.status_code == 200 and "limites não puderam ser carregados" in r.text and "tokens (" not in r.text
    assert "gemini" in r.text                                                   # os modelos do usuário ainda aparecem


def test_unavailable_access_policy_shows_the_warning_only():
    r, _, _ = page_for("ana@corp.local", access=None)
    assert r.status_code == 200 and "limites não puderam ser carregados" in r.text


# --- núcleo compartilhado com o gateway -------------------------------------------------------------------------------------------

def test_service_uses_the_gateway_core_for_precedence():
    import asyncio
    access = parse_access(__import__("yaml").safe_load(ACCESS))
    quotas = CORE.parse_quotas(__import__("yaml").safe_load(QUOTAS))
    store = FakeStore(usage={"bruno@corp.local": (1, 0.0), "ana@corp.local": (1, 0.0)})
    s_bruno = asyncio.run(service.build_summary("bruno@corp.local", access, quotas, store, CORE, now=NOW))
    s_ana = asyncio.run(service.build_summary("ana@corp.local", access, quotas, store, CORE, now=NOW))
    gemini = lambda s: next(m for m in s["models"] if m["name"] == "gemini")           # noqa: E731
    bruno_limits = sorted(r["tokens"]["limit"] for r in gemini(s_bruno)["rules"] if r["tokens"])
    ana_limits = sorted(r["tokens"]["limit"] for r in gemini(s_ana)["rules"] if r["tokens"])
    assert bruno_limits == [50000, 2000000] and ana_limits == [50000, 700000]
    # mesma resposta do núcleo usado pelo hook
    direct = [r.name for r in quotas.applicable("bruno@corp.local", ("FINANCE",), "gemini")]
    assert direct == ["geral-diaria", "bruno-mais", "empresa"]


def test_dates_are_shown_in_the_quota_timezone():
    assert service.fmt_dt(datetime(2026, 12, 18, 2, 30, tzinfo=timezone.utc)) == "17/12/2026 23:30"      # UTC-3
    assert service.fmt_dt("2027-01-01T03:00:00+00:00", with_time=False) == "01/01/2027"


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
