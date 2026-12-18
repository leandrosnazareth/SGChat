"""Portal "Meu consumo" — Corporate AI Platform. Cada usuário vê o PRÓPRIO consumo e as cotas por modelo.

- login com a conta do portal de chat (validada pelo LibreChat; este serviço não guarda senhas);
- mostra só dados do e-mail da sessão: o e-mail nunca vem da requisição, só do cookie assinado;
- lê o consumo pelas funções SQL usage_events/usage_sum (papel usage_portal, sem acesso a tabelas), só metadados;
- os limites vêm de quotas.yaml e model-access.yaml pelo MESMO núcleo do gateway (quota_core): o que a página mostra é
  o que o gateway aplica (inclusive a precedência `override`);
- HTML sem JavaScript, cookie Secure/HttpOnly/SameSite=Strict, CSRF no logout, cabeçalhos de segurança.
"""

import logging
import os
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import service
from .policy import FileStore, load_core, parse_access
from .session import SessionSigner
from .store import StoreUnavailable, UsageStore

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("usage_portal")

COOKIE = "usage_session"
HERE = os.path.dirname(os.path.abspath(__file__))
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class Denied(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class Portal:
    """Estado e regras (separado das rotas para os testes unitários)."""

    def __init__(self, access_store, quota_store, store, signer, core, librechat_url: str, transport=None,
                 session_minutes: int = 60, default_actions: dict | None = None):
        self.access_store, self.quota_store, self.store = access_store, quota_store, store
        self.signer, self.core = signer, core
        self.librechat_url, self.transport = librechat_url.rstrip("/"), transport
        self.session_minutes = session_minutes
        self.default_actions = default_actions or {}

    def who(self, request: Request) -> dict | None:
        claims = self.signer.verify(request.cookies.get(COOKIE))
        if claims is None:
            return None
        return {"email": claims["sub"], "claims": claims, "csrf": self.signer.csrf(claims)}

    async def check_password(self, email: str, password: str, ip: str) -> bool | None:
        """Valida no LibreChat e encerra a sessão aberta lá. None = excesso de tentativas (limite por IP do LibreChat)."""
        try:
            async with httpx.AsyncClient(timeout=15, transport=self.transport) as client:
                resp = await client.post(f"{self.librechat_url}/api/auth/login", json={"email": email, "password": password},
                                         headers={"X-Forwarded-For": ip})
                if resp.status_code == 429:
                    return None
                if resp.status_code != 200:
                    return False
                data = resp.json()
                if str((data.get("user") or {}).get("email", "")).lower() != email.lower():
                    return False
                try:
                    await client.post(f"{self.librechat_url}/api/auth/logout",
                                      headers={"Authorization": f"Bearer {data.get('token', '')}"},
                                      cookies={"refreshToken": resp.cookies.get("refreshToken", "")})
                except httpx.HTTPError:
                    pass
                return True
        except (httpx.HTTPError, ValueError) as err:
            logger.error("login: LibreChat indisponível (%s)", type(err).__name__)
            raise Denied(503, "Serviço de autenticação indisponível.") from err

    async def login(self, email: str, password: str, ip: str) -> tuple:
        email = (email or "").strip().lower()
        if not email or not password:
            raise Denied(400, "Informe e-mail e senha.")
        valid = await self.check_password(email, password, ip)
        if valid is None:
            raise Denied(429, "Muitas tentativas de login a partir deste endereço; aguarde alguns minutos.")
        if not valid:
            raise Denied(401, "E-mail ou senha inválidos.")
        return self.signer.issue(email, self.session_minutes)

    async def summary(self, user: dict) -> dict:
        """Só do e-mail da sessão; falha de leitura vira Denied(503) (nunca mostra números inventados)."""
        try:
            return await service.build_summary(user["email"], self.access_store.get(), self.quota_store.get(), self.store,
                                               self.core, default_actions=self.default_actions)
        except StoreUnavailable as err:
            raise Denied(503, "O consumo está indisponível agora. Tente de novo em alguns minutos.") from err


def create_app(portal: Portal | None = None) -> FastAPI:
    if portal is None:
        core = load_core()
        portal = Portal(
            FileStore(os.environ.get("MODEL_ACCESS_POLICY_PATH", "/app/policies/model-access.yaml"), parse_access, "model-access.yaml"),
            FileStore(os.environ.get("QUOTA_POLICY_PATH", "/app/policies/quotas.yaml"), lambda raw: core.parse_quotas(raw), "quotas.yaml"),
            UsageStore(os.environ["USAGE_DATABASE_URL"]),
            SessionSigner(os.environ["USAGE_SESSION_SECRET"]),
            core,
            os.environ.get("LIBRECHAT_URL", "http://librechat:3080"),
            session_minutes=int(os.environ.get("USAGE_SESSION_MINUTES", "60")),
            default_actions={"tokens": os.environ.get("TOKEN_QUOTA_ACTION", "LOCAL_FALLBACK").strip().upper(),
                             "cost": os.environ.get("BUDGET_ACTION", "LOCAL_FALLBACK").strip().upper()},
        )
        portal.access_store.get()
        portal.quota_store.get()

    app = FastAPI(title="Meu consumo", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.portal = portal
    templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))
    templates.env.filters["num"] = lambda value: f"{int(value or 0):,}".replace(",", ".")
    app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        return response

    def ip_of(request: Request) -> str:
        return request.client.host if request.client else ""

    def page(request: Request, name: str, user: dict | None, status: int = 200, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, name, {"user": user, **ctx}, status_code=status)

    def set_cookie(response: Response, token: str, claims: dict) -> Response:
        secure = os.environ.get("USAGE_COOKIE_SECURE", "true").strip().lower() != "false"
        response.set_cookie(COOKIE, token, max_age=max(0, claims["exp"] - int(time.time())), httponly=True,
                            samesite="strict", path="/", secure=secure)
        return response

    @app.get("/health")
    async def health():
        ok = await portal.store.ping()
        return JSONResponse({"status": "ok" if ok else "database_unavailable"}, status_code=200 if ok else 503)

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        return page(request, "login.html", None)

    @app.post("/login")
    async def login_post(request: Request):
        data = {k: v for k, v in (await request.form()).items()}
        try:
            token, claims = await portal.login(data.get("email", ""), data.get("password", ""), ip_of(request))
        except Denied as err:
            return page(request, "login.html", None, status=err.status, message=err.message, email=data.get("email", ""))
        return set_cookie(RedirectResponse("/", status_code=303), token, claims)

    @app.post("/logout")
    async def logout(request: Request):
        user = portal.who(request)
        data = {k: v for k, v in (await request.form()).items()}
        response = RedirectResponse("/login", status_code=303)
        if user and portal.signer.csrf_ok(user["claims"], data.get("csrf")):
            portal.signer.revoke(user["claims"])
            response.delete_cookie(COOKIE, path="/")
        return response

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request):
        user = portal.who(request)
        if user is None:
            return RedirectResponse("/login", status_code=303)
        try:
            summary = await portal.summary(user)
        except Denied as err:
            return page(request, "error.html", user, status=err.status, message=err.message)
        return page(request, "summary.html", user, summary=summary)

    @app.get("/api/me")
    async def api_me(request: Request):
        user = portal.who(request)
        if user is None:
            return JSONResponse({"error": "Sessão ausente ou expirada."}, status_code=401)
        try:
            return await portal.summary(user)
        except Denied as err:
            return JSONResponse({"error": err.message}, status_code=err.status)

    return app


app = create_app() if os.environ.get("USAGE_SESSION_SECRET") else None
