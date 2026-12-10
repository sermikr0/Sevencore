"""OAuth 2.1 for the API and the MCP server: Claude (or another client) signs in with a panel account.

  GET  /.well-known/oauth-protected-resource[/mcp]   RFC 9728: who protects /mcp
  GET  /.well-known/oauth-authorization-server       RFC 8414: endpoints and what they support
  POST /oauth/register                               RFC 7591 dynamic client registration (stateless, signed client_id)
  GET  /oauth/authorize, POST /oauth/authorize       sign-in page: panel username + password, then back to the client
  POST /oauth/token                                  authorization_code (PKCE S256 only) and refresh_token (rotated)
  POST /oauth/revoke                                 RFC 7009

The person signs in with the same account as the panel, so the API sees exactly what they see there (a manager
only their department and assigned people). Every token belongs to a row in oauth_grants. Access ends when the
row is revoked (panel: Settings -> Claude), or when the account is deleted, demoted or gets a new password.
Redirects go only to Claude (claude.ai, claude.com) or to a loopback address (Claude Code, local tools);
OAUTH_REDIRECT_HOSTS adds hosts. API_TOKEN (optional, 32+ characters) is a fixed admin token for scripts.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from accounts import ADMIN_ROLES, AccountError
from panel.api import ApiError
from panel.data import utc

log = logging.getLogger("sevencore.oauth")
SCOPE = "attendance.read"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 120
FORM_TTL = 900
CLAUDE_HOSTS = ("claude.ai", "claude.com")
LOOPBACK = ("localhost", "127.0.0.1", "::1")
GRANT_ID = re.compile(r"^g[0-9a-f]{32}$")
NOSTORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, *", "Access-Control-Expose-Headers": "WWW-Authenticate",
        "Access-Control-Max-Age": "600"}
API_USER = {"kind": "admin", "id": "api-token", "username": "api-token", "display_name": "API token", "role": "Admin"}
GLYPH = ('<svg viewBox="0 0 24 24" fill="none" stroke="#0a0a0a" stroke-width="2.4" stroke-linecap="round"><path d="M17 7.5C15.8 '
         '6 14 5.2 12 5.2c-3 0-5 1.6-5 3.6 0 4.6 10 2.5 10 7 0 2-2.2 3.6-5.2 3.6-2 0-3.9-.8-5-2.3"/></svg>')

TEXT = {
    "uz": {"brand": "davomat tizimi", "title_a": "Claude'ga", "title_b": "ruxsat",
           "sub": "Claude Sevencore davomat ma'lumotlarini ko'rishi uchun panel login va parolingiz bilan kiring.",
           "client": "Ilova", "back": "Qaytish manzili",
           "read": "Faqat o'qish: davomat, check-in / check-out, hisobotlar, xodimlar, smenalar. Hech narsa o'zgartirilmaydi.",
           "role": "Panelda o'zingiz ko'radigan ma'lumotlar ko'rinadi (menejer — faqat o'z bo'limi).",
           "loop": "Qaytish manzili shu kompyuterning o'zi (localhost). Faqat o'zingiz ishga tushirgan dastur bo'lsa davom eting.",
           "login": "Login", "pw": "Parol", "allow": "Kirish va ruxsat berish", "deny": "Bekor qilish",
           "bad": "Login yoki parol noto'g'ri", "many": "Urinishlar ko'p. 10 daqiqadan keyin qayta urinib ko'ring",
           "norole": "Bu akkauntga rol berilmagan", "foot": "Ruxsatni panelda bekor qilish mumkin: Sozlamalar → Claude",
           "expired": "Sahifa eskirgan. Claude'da ulanishni qaytadan boshlang.",
           "unknown": "Noma'lum ilova yoki qaytish manzili. Claude'da ulanishni qaytadan boshlang.", "oops": "Xatolik"},
    "ru": {"brand": "учёт посещаемости", "title_a": "Доступ для", "title_b": "Claude",
           "sub": "Войдите с логином и паролем панели, чтобы Claude мог видеть данные посещаемости Sevencore.",
           "client": "Приложение", "back": "Адрес возврата",
           "read": "Только чтение: посещаемость, отметки прихода и ухода, отчёты, сотрудники, смены. Ничего не изменяется.",
           "role": "Видно то же, что вы видите в панели (менеджер — только свой отдел).",
           "loop": "Адрес возврата — этот же компьютер (localhost). Продолжайте, только если приложение запустили вы.",
           "login": "Логин", "pw": "Пароль", "allow": "Войти и разрешить", "deny": "Отмена",
           "bad": "Неверный логин или пароль", "many": "Слишком много попыток. Повторите через 10 минут",
           "norole": "У этого аккаунта нет роли", "foot": "Доступ можно отозвать в панели: Настройки → Claude",
           "expired": "Страница устарела. Начните подключение в Claude заново.",
           "unknown": "Неизвестное приложение или адрес возврата. Начните подключение в Claude заново.", "oops": "Ошибка"},
    "en": {"brand": "attendance system", "title_a": "Allow", "title_b": "Claude",
           "sub": "Sign in with your panel username and password so Claude can read Sevencore attendance data.",
           "client": "App", "back": "Returns to",
           "read": "Read only: attendance, check-ins and check-outs, reports, employees, shifts. Nothing is changed.",
           "role": "It sees what you see in the panel (a manager only their department).",
           "loop": "The return address is this computer (localhost). Continue only if you started that app yourself.",
           "login": "Username", "pw": "Password", "allow": "Sign in and allow", "deny": "Cancel",
           "bad": "Wrong username or password", "many": "Too many attempts. Try again in 10 minutes",
           "norole": "This account has no role", "foot": "You can revoke access in the panel: Settings → Claude",
           "expired": "This page expired. Start connecting again in Claude.",
           "unknown": "Unknown app or return address. Start connecting again in Claude.", "oops": "Error"},
}


class Unauthorized(Exception):
    def __init__(self, error: str | None = None, description: str = ""):
        super().__init__(description or "unauthorized")
        self.error, self.description = error, description


class OAuthError(Exception):
    def __init__(self, error: str, description: str = "", status: int = 400):
        super().__init__(description or error)
        self.error, self.description, self.status = error, description, status


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


class OAuth:
    def __init__(self, env: dict, accounts, data, secret: str):
        self.accounts, self.data = accounts, data
        self.key = hmac.new(secret.encode(), b"sevencore-oauth-v1", hashlib.sha256).digest()
        self.public_base = env.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
        token = env.get("API_TOKEN", "").strip()
        self.api_token = token if len(token) >= 32 else ""
        if token and not self.api_token:
            log.warning("API_TOKEN is shorter than 32 characters and is ignored")
        extra = {h.strip().lower() for h in env.get("OAUTH_REDIRECT_HOSTS", "").split(",") if h.strip()}
        self.redirect_hosts = set(CLAUDE_HOSTS) | extra
        self.used_codes: dict[str, float] = {}
        self.touched: dict[str, float] = {}
        self.hits: dict[str, deque] = defaultdict(deque)
        self.routes = [
            Route("/.well-known/oauth-protected-resource", self.resource_meta, methods=["GET", "OPTIONS"]),
            Route("/.well-known/oauth-protected-resource/{path:path}", self.resource_meta, methods=["GET", "OPTIONS"]),
            Route("/.well-known/oauth-authorization-server", self.server_meta, methods=["GET", "OPTIONS"]),
            Route("/oauth/register", self.register, methods=["POST", "OPTIONS"]),
            Route("/oauth/authorize", self.authorize, methods=["GET", "POST"]),
            Route("/oauth/token", self.token, methods=["POST", "OPTIONS"]),
            Route("/oauth/revoke", self.revoke, methods=["POST", "OPTIONS"]),
        ]

    # ------------------------------------------------------------ plumbing

    def base(self, request: Request) -> str:
        """This server's public address as the client used it (sevencore.uz or the onrender.com name)."""
        return self.public_base or f"{request.url.scheme}://{request.url.netloc}"

    def _mac(self, kind: str, body: str) -> str:
        return b64(hmac.new(self.key, f"{kind}.{body}".encode(), hashlib.sha256).digest())

    def seal(self, kind: str, payload: dict) -> str:
        body = b64(json.dumps(payload, separators=(",", ":")).encode())
        return f"{body}.{self._mac(kind, body)}"

    def unseal(self, kind: str, token: str | None) -> dict | None:
        if not token or token.count(".") != 1:
            return None
        body, sig = token.split(".")
        if not hmac.compare_digest(self._mac(kind, body), sig):
            return None
        try:
            data = json.loads(unb64(body))
        except ValueError:
            return None
        if not isinstance(data, dict) or ("exp" in data and data["exp"] < time.time()):
            return None
        return data

    def limited(self, key: str, limit: int, window: float) -> bool:
        q, now = self.hits[key], time.monotonic()
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return True
        q.append(now)
        return False

    @staticmethod
    def ip(request: Request) -> str:
        return request.client.host if request.client else "?"

    @staticmethod
    def options() -> Response:
        return Response(status_code=204, headers=CORS)

    @staticmethod
    def fail(exc: OAuthError) -> JSONResponse:
        body = {"error": exc.error}
        if exc.description:
            body["error_description"] = exc.description
        headers = {**CORS, **NOSTORE}
        if exc.status == 401:
            headers["WWW-Authenticate"] = 'Basic realm="sevencore"'
        return JSONResponse(body, status_code=exc.status, headers=headers)

    @staticmethod
    async def fields(request: Request) -> dict[str, str]:
        raw = await request.body()
        if len(raw) > 16_000:
            raise OAuthError("invalid_request", "Request too large.")
        if request.headers.get("content-type", "").startswith("application/json"):
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                raise OAuthError("invalid_request", "Bad JSON.") from None
            return {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        return dict(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True))

    def lang(self, request: Request) -> str:
        for part in request.headers.get("accept-language", "").lower().split(","):
            code = part.strip()[:2]
            if code in TEXT:
                return code
        return "uz"

    def redirect_ok(self, uri: str) -> bool:
        try:
            u = urlsplit(uri)
            host = (u.hostname or "").lower()
        except ValueError:
            return False
        if u.fragment or not host or u.username or u.password:
            return False
        if u.scheme == "http" and host in LOOPBACK:
            return True
        return u.scheme == "https" and host in self.redirect_hosts

    @staticmethod
    def same_redirect(registered: str, given: str) -> bool:
        """Exact match, except that a loopback redirect may use any port (RFC 8252 7.3; Claude Code)."""
        if registered == given:
            return True
        try:
            a, b = urlsplit(registered), urlsplit(given)
            return (a.scheme == b.scheme == "http" and a.hostname in LOOPBACK and a.hostname == b.hostname
                    and a.path == b.path and a.query == b.query)
        except ValueError:
            return False

    def resource_ok(self, request: Request, resource: str) -> bool:
        base = self.base(request)
        return resource.rstrip("/") in (base, f"{base}/mcp", f"{base}/api/v1")

    def client(self, client_id: str | None) -> dict | None:
        return self.unseal("client", client_id[4:]) if client_id and client_id.startswith("scc_") else None

    def client_secret(self, client_id: str) -> str:
        return b64(hmac.new(self.key, f"client-secret.{client_id}".encode(), hashlib.sha256).digest())

    def pw(self, row: dict) -> str:
        """Fingerprint of the account's password hash: a new password ends the account's connections."""
        return b64(hmac.new(self.key, f"pw.{row.get('password') or ''}".encode(), hashlib.sha256).digest())[:22]

    # ------------------------------------------------------------ discovery

    async def resource_meta(self, request: Request) -> Response:
        if request.method == "OPTIONS":
            return self.options()
        base = self.base(request)
        return JSONResponse({"resource": f"{base}/mcp", "authorization_servers": [base], "scopes_supported": [SCOPE],
                             "bearer_methods_supported": ["header"], "resource_name": "Sevencore Attendance",
                             "resource_documentation": f"{base}/api/v1"}, headers=CORS)

    async def server_meta(self, request: Request) -> Response:
        if request.method == "OPTIONS":
            return self.options()
        base = self.base(request)
        methods = ["none", "client_secret_post", "client_secret_basic"]
        return JSONResponse({
            "issuer": base, "authorization_endpoint": f"{base}/oauth/authorize", "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register", "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"], "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"], "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": methods, "revocation_endpoint_auth_methods_supported": methods,
            "scopes_supported": [SCOPE, "offline_access"], "authorization_response_iss_parameter_supported": True,
            "service_documentation": f"{base}/api/v1"}, headers=CORS)

    # ------------------------------------------------------------ registration (RFC 7591)

    async def register(self, request: Request) -> Response:
        if request.method == "OPTIONS":
            return self.options()
        try:
            if self.limited(f"reg:{self.ip(request)}", 30, 3600):
                raise OAuthError("invalid_request", "Too many registrations; try again later.", 429)
            raw = await request.body()
            if len(raw) > 16_000:
                raise OAuthError("invalid_client_metadata", "Request too large.")
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                raise OAuthError("invalid_client_metadata", "The body must be JSON.") from None
            if not isinstance(body, dict):
                raise OAuthError("invalid_client_metadata", "The body must be a JSON object.")
            uris = body.get("redirect_uris")
            if not isinstance(uris, list) or not 1 <= len(uris) <= 10 or \
                    not all(isinstance(u, str) and len(u) <= 500 for u in uris):
                raise OAuthError("invalid_redirect_uri", "redirect_uris must list 1 to 10 addresses.")
            bad = [u for u in uris if not self.redirect_ok(u)]
            if bad:
                raise OAuthError("invalid_redirect_uri", "Only Claude (https://claude.ai, https://claude.com) or a "
                                 f"loopback address can receive sign-ins here, not {bad[0]}.")
            method = body.get("token_endpoint_auth_method") or "client_secret_basic"     # RFC 7591 default
            if method not in ("none", "client_secret_post", "client_secret_basic"):
                raise OAuthError("invalid_client_metadata", f"token_endpoint_auth_method {method!r} is not supported.")
            grants = body.get("grant_types") or ["authorization_code"]
            if not isinstance(grants, list) or "authorization_code" not in grants or \
                    any(g not in ("authorization_code", "refresh_token") for g in grants):
                raise OAuthError("invalid_client_metadata", "grant_types: authorization_code and refresh_token only.")
            if (body.get("response_types") or ["code"]) != ["code"]:
                raise OAuthError("invalid_client_metadata", "response_types: code only.")
            name = " ".join(str(body.get("client_name") or "").split())[:80] or "MCP client"
            issued = int(time.time())
            client_id = "scc_" + self.seal("client", {"r": uris, "n": name, "m": method, "t": issued})
            out = {"client_id": client_id, "client_id_issued_at": issued, "client_name": name, "redirect_uris": uris,
                   "token_endpoint_auth_method": method, "grant_types": ["authorization_code", "refresh_token"],
                   "response_types": ["code"], "scope": SCOPE}
            if body.get("application_type") in ("web", "native"):
                out["application_type"] = body["application_type"]
            if method != "none":
                out.update(client_secret=self.client_secret(client_id), client_secret_expires_at=0)
            log.info("OAuth client registered: %s -> %s", name, ", ".join(urlsplit(u).hostname or "?" for u in uris))
            return JSONResponse(out, status_code=201, headers={**CORS, **NOSTORE})
        except OAuthError as exc:
            return self.fail(exc)

    # ------------------------------------------------------------ authorization (sign-in page)

    async def authorize(self, request: Request) -> Response:
        if request.method == "POST":
            return await self.authorize_post(request)
        qp, t = request.query_params, TEXT[self.lang(request)]
        client_id = qp.get("client_id", "")
        client = self.client(client_id)
        redirect_uri = qp.get("redirect_uri") or (client["r"][0] if client and len(client["r"]) == 1 else "")
        if not client or not any(self.same_redirect(r, redirect_uri) for r in client["r"]):
            return self.message_page(t, t["unknown"], 400)
        state = qp.get("state")
        if qp.get("response_type") != "code":
            return self.back(request, redirect_uri, {"error": "unsupported_response_type", "state": state})
        challenge = qp.get("code_challenge", "")
        if qp.get("code_challenge_method") != "S256" or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", challenge):
            return self.back(request, redirect_uri, {"error": "invalid_request", "state": state,
                                                     "error_description": "PKCE with code_challenge_method=S256 is required."})
        resource = qp.get("resource")
        if resource and not self.resource_ok(request, resource):
            return self.back(request, redirect_uri, {"error": "invalid_target", "state": state})
        form = self.seal("form", {"c": client_id, "r": redirect_uri, "ch": challenge, "s": state, "res": resource,
                                  "exp": int(time.time()) + FORM_TTL})
        return self.login_page(request, t, form, client, redirect_uri)

    async def authorize_post(self, request: Request) -> Response:
        t = TEXT[self.lang(request)]
        origin = request.headers.get("origin")
        if origin and origin != self.base(request):
            return self.message_page(t, t["expired"], 403)
        try:
            fields = await self.fields(request)
        except OAuthError:
            return self.message_page(t, t["expired"], 400)
        ctx = self.unseal("form", fields.get("form"))
        client = self.client(ctx["c"]) if ctx else None
        if not ctx or not client:
            return self.message_page(t, t["expired"], 400)
        if fields.get("action") == "deny":
            return self.back(request, ctx["r"], {"error": "access_denied", "state": ctx.get("s")})
        username = fields.get("username", "").strip()
        try:
            kind, row = await self.accounts.login(self.ip(request), username, fields.get("password", ""))
        except AccountError as exc:
            msg = t["many"] if exc.status == 429 else t["norole"] if exc.status == 403 else t["bad"]
            return self.login_page(request, t, fields.get("form"), client, ctx["r"], error=msg, username=username,
                                   status=exc.status)
        code = "scac_" + self.seal("code", {"k": kind, "u": str(row["id"]), "c": sha(ctx["c"]), "r": ctx["r"],
                                            "ch": ctx["ch"], "res": ctx.get("res"), "n": secrets.token_hex(8),
                                            "exp": int(time.time()) + CODE_TTL})
        log.info("OAuth sign-in: %s (%s) allowed %s", row.get("username"), kind, client["n"])
        return self.back(request, ctx["r"], {"code": code, "state": ctx.get("s")})

    def back(self, request: Request, uri: str, params: dict) -> Response:
        params = {k: v for k, v in params.items() if v is not None}
        params["iss"] = self.base(request)                     # RFC 9207
        sep = "&" if urlsplit(uri).query else "?"
        return RedirectResponse(uri + sep + urlencode(params), status_code=303, headers=NOSTORE)

    def page(self, t: dict, inner: str, status: int, form_action: str = "") -> HTMLResponse:
        doc = ("<!doctype html><html lang=\"uz\"><head><meta charset=\"utf-8\">"
               "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\">"
               "<meta name=\"theme-color\" content=\"#09090b\"><title>sevencore · Claude</title>"
               "<link rel=\"icon\" type=\"image/svg+xml\" href=\"/panel/assets/favicon.svg\">"
               "<link rel=\"stylesheet\" href=\"https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600;700&amp;"
               "family=Geist+Mono:wght@400;500;600&amp;family=Instrument+Serif:ital@0;1&amp;display=swap\">"
               "<link rel=\"stylesheet\" href=\"/panel/assets/sevencore.css\"></head><body><main class=\"gate\">"
               "<div class=\"dotgrid\"></div><div class=\"orbit o2\"></div><div class=\"orbit\"></div>"
               f"{inner}</main></body></html>")
        csp = ("default-src 'none'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
               "font-src https://fonts.gstatic.com; img-src 'self' data:; "
               f"form-action 'self' {form_action}; frame-ancestors 'none'; base-uri 'none'")
        return HTMLResponse(doc, status_code=status, headers={
            "Content-Security-Policy": csp.replace("  ", " "), "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff", **NOSTORE})

    def mark(self, t: dict) -> str:
        return (f"<div class=\"mark\"><span class=\"glyph\">{GLYPH}</span><span><b>sevencore</b>"
                f"<small>{html.escape(t['brand'])}</small></span></div>")

    def message_page(self, t: dict, text: str, status: int) -> HTMLResponse:
        return self.page(t, f"<div class=\"gate-card\">{self.mark(t)}<h1>{html.escape(t['oops'])}</h1>"
                            f"<div class=\"gate-err\">{html.escape(text)}</div></div>", status)

    def login_page(self, request: Request, t: dict, form: str, client: dict, redirect_uri: str, error: str | None = None,
                   username: str = "", status: int = 200) -> HTMLResponse:
        e = html.escape
        u = urlsplit(redirect_uri)
        host = u.hostname or "?"
        origin = f"{u.scheme}://{u.netloc}"
        loop = host in LOOPBACK
        box = ("<div class=\"hint\" style=\"display:grid;gap:8px\">"
               f"<div><span class=\"t3\">{e(t['client'])}:</span> <b>{e(client['n'])}</b></div>"
               f"<div><span class=\"t3\">{e(t['back'])}:</span> <b>{e(host)}</b></div>"
               f"<div>{e(t['read'])}</div><div class=\"t3\">{e(t['role'])}</div></div>")
        if loop:
            box += f"<div class=\"gate-err\">{e(t['loop'])}</div>"
        inner = (f"<form class=\"gate-card\" method=\"post\" action=\"/oauth/authorize\">{self.mark(t)}"
                 f"<h1>{e(t['title_a'])} <b>{e(t['title_b'])}</b></h1><p>{e(t['sub'])}</p>{box}"
                 + (f"<div class=\"gate-err\">{e(error)}</div>" if error else "")
                 + f"<input type=\"hidden\" name=\"form\" value=\"{e(form)}\">"
                 f"<label class=\"fld\"><span>{e(t['login'])}</span><input class=\"in\" name=\"username\" value=\"{e(username)}\" "
                 "autocomplete=\"username\" autocapitalize=\"none\" spellcheck=\"false\" required autofocus></label>"
                 f"<label class=\"fld\"><span>{e(t['pw'])}</span><input class=\"in\" name=\"password\" type=\"password\" "
                 "autocomplete=\"current-password\" required></label>"
                 f"<button class=\"btn go\" type=\"submit\" name=\"action\" value=\"allow\">{e(t['allow'])}</button>"
                 f"<button class=\"btn line\" type=\"submit\" name=\"action\" value=\"deny\" formnovalidate>{e(t['deny'])}</button>"
                 f"<div class=\"gate-foot\"><span>{e(t['foot'])}</span></div></form>")
        return self.page(t, inner, status, form_action=origin)

    # ------------------------------------------------------------ tokens

    async def token(self, request: Request) -> Response:
        if request.method == "OPTIONS":
            return self.options()
        try:
            fields = await self.fields(request)
            client_id, client = self.authenticate_client(request, fields)
            grant_type = fields.get("grant_type")
            if grant_type == "authorization_code":
                return await self.exchange(request, fields, client_id, client)
            if grant_type == "refresh_token":
                return await self.refresh(fields, client_id)
            raise OAuthError("unsupported_grant_type", "authorization_code or refresh_token.")
        except OAuthError as exc:
            return self.fail(exc)

    def authenticate_client(self, request: Request, fields: dict) -> tuple[str, dict]:
        client_id, secret = fields.get("client_id"), fields.get("client_secret")
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("basic "):
            try:
                user, _, pwd = base64.b64decode(auth[6:].strip()).decode().partition(":")
                client_id, secret = unquote(user), unquote(pwd)
            except ValueError:
                raise OAuthError("invalid_client", "Bad client credentials.", 401) from None
        client = self.client(client_id)
        if not client:
            raise OAuthError("invalid_client", "Unknown client. Register again.", 401)
        if client["m"] != "none" and not (secret and hmac.compare_digest(secret, self.client_secret(client_id))):
            raise OAuthError("invalid_client", "Client authentication failed.", 401)
        return client_id, client

    async def exchange(self, request: Request, fields: dict, client_id: str, client: dict) -> Response:
        code = fields.get("code", "")
        data = self.unseal("code", code[5:]) if code.startswith("scac_") else None
        if not data or not hmac.compare_digest(data["c"], sha(client_id)):
            raise OAuthError("invalid_grant", "The authorization code is invalid or expired.")
        now = time.time()
        self.used_codes = {n: exp for n, exp in self.used_codes.items() if exp > now}
        if data["n"] in self.used_codes:
            raise OAuthError("invalid_grant", "The authorization code was already used.")
        self.used_codes[data["n"]] = data["exp"]
        if fields.get("redirect_uri") and fields["redirect_uri"] != data["r"]:
            raise OAuthError("invalid_grant", "redirect_uri does not match the authorization request.")
        verifier = fields.get("code_verifier", "")
        if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier) or \
                not hmac.compare_digest(b64(hashlib.sha256(verifier.encode()).digest()), data["ch"]):
            raise OAuthError("invalid_grant", "PKCE verification failed.")
        if fields.get("resource") and not self.resource_ok(request, fields["resource"]):
            raise OAuthError("invalid_target", "Unknown resource.")
        row = await self.accounts._by_id(data["k"], data["u"])
        if not row or (data["k"] == "admin" and row.get("role") not in ADMIN_ROLES):
            raise OAuthError("invalid_grant", "The account no longer exists.")
        grant_id, secret, at = "g" + uuid.uuid4().hex, secrets.token_urlsafe(32), now_utc()
        await self.data.write("POST", "oauth_grants", None, {
            "id": grant_id, "user_kind": data["k"], "user_id": data["u"], "username": row.get("username"),
            "client_id_hash": sha(client_id), "client_name": client["n"], "scope": SCOPE, "refresh_hash": sha(secret),
            "pw": self.pw(row), "created_at": utc(at), "last_used_at": utc(at), "expires_at": utc(at + timedelta(seconds=REFRESH_TTL))},
            prefer="return=minimal")
        log.info("OAuth connection %s opened for %s (%s)", grant_id[:9], row.get("username"), client["n"])
        return self.tokens(grant_id, secret)

    async def refresh(self, fields: dict, client_id: str) -> Response:
        token = fields.get("refresh_token", "")
        gid, _, secret = token[5:].partition(".") if token.startswith("scrt_") else ("", "", "")
        grant = await self.grant(gid)
        if not grant or not self.alive(grant) or not hmac.compare_digest(grant.get("client_id_hash") or "", sha(client_id)) \
                or not hmac.compare_digest(grant.get("refresh_hash") or "", sha(secret)):
            raise OAuthError("invalid_grant", "The refresh token is invalid, expired or revoked.")
        if not await self.user_of(grant):
            raise OAuthError("invalid_grant", "The account changed; connect again.")
        new, at = secrets.token_urlsafe(32), now_utc()
        rows = await self.data.write("PATCH", "oauth_grants", {"id": f"eq.{gid}", "refresh_hash": f"eq.{grant['refresh_hash']}"},
                                     {"refresh_hash": sha(new), "last_used_at": utc(at),
                                      "expires_at": utc(at + timedelta(seconds=REFRESH_TTL))})
        if not rows:                                          # another refresh with the same token won the race
            raise OAuthError("invalid_grant", "The refresh token was already used.")
        return self.tokens(gid, new)

    def tokens(self, grant_id: str, secret: str) -> JSONResponse:
        access = "scat_" + self.seal("access", {"g": grant_id, "exp": int(time.time()) + ACCESS_TTL})
        return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
                             "refresh_token": f"scrt_{grant_id}.{secret}", "scope": SCOPE}, headers={**CORS, **NOSTORE})

    async def revoke(self, request: Request) -> Response:
        if request.method == "OPTIONS":
            return self.options()
        try:
            fields = await self.fields(request)
        except OAuthError as exc:
            return self.fail(exc)
        token = fields.get("token", "")
        gid = None
        if token.startswith("scrt_"):
            g, _, secret = token[5:].partition(".")
            grant = await self.grant(g)
            if grant and hmac.compare_digest(grant.get("refresh_hash") or "", sha(secret)):
                gid = g
        elif token.startswith("scat_"):
            data = self.unseal("access", token[5:])
            gid = data["g"] if data else None
        if gid:
            await self.end(gid)
        return Response(status_code=200, headers={**CORS, **NOSTORE})

    # ------------------------------------------------------------ grants

    async def grant(self, gid: str) -> dict | None:
        if not GRANT_ID.match(gid or ""):
            return None
        rows = await self.data.get("oauth_grants", {"id": f"eq.{gid}", "select": "*"})
        return rows[0] if rows else None

    @staticmethod
    def alive(grant: dict) -> bool:
        if grant.get("revoked_at"):
            return False
        try:
            return datetime.fromisoformat(str(grant["expires_at"]).replace("Z", "+00:00")) > now_utc()
        except (KeyError, ValueError):
            return False

    async def user_of(self, grant: dict) -> dict | None:
        row = await self.accounts._by_id(grant["user_kind"], grant["user_id"])
        if not row or (grant["user_kind"] == "admin" and row.get("role") not in ADMIN_ROLES):
            return None
        if not hmac.compare_digest(self.pw(row), grant.get("pw") or ""):
            return None
        return self.accounts.public(grant["user_kind"], row)

    async def end(self, gid: str) -> None:
        await self.data.write("PATCH", "oauth_grants", {"id": f"eq.{gid}", "revoked_at": "is.null"},
                              {"revoked_at": utc(now_utc())}, prefer="return=minimal")
        log.info("OAuth connection %s revoked", gid[:9])

    async def verify(self, request: Request) -> dict:
        """The signed-in user behind a request's Bearer token (or the API_TOKEN admin), else Unauthorized."""
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise Unauthorized()
        if self.api_token and hmac.compare_digest(token.encode(), self.api_token.encode()):
            return dict(API_USER)
        data = self.unseal("access", token[5:]) if token.startswith("scat_") else None
        if not data:
            raise Unauthorized("invalid_token", "The access token is invalid or expired.")
        grant = await self.grant(data["g"])
        if not grant or not self.alive(grant):
            raise Unauthorized("invalid_token", "Access was revoked.")
        user = await self.user_of(grant)
        if not user:
            raise Unauthorized("invalid_token", "The account changed; connect again.")
        now = time.monotonic()
        if now - self.touched.get(grant["id"], 0) > 300:          # last use, written at most every 5 minutes
            self.touched[grant["id"]] = now
            await self.data.write("PATCH", "oauth_grants", {"id": f"eq.{grant['id']}"}, {"last_used_at": utc(now_utc())},
                                  prefer="return=minimal")
        return user

    def challenge(self, request: Request, exc: Unauthorized) -> dict:
        """WWW-Authenticate for a 401: where Claude finds the sign-in (RFC 9728)."""
        parts = []
        if exc.error:
            parts += [f'error="{exc.error}"', f'error_description="{exc.description}"']
        parts += [f'resource_metadata="{self.base(request)}/.well-known/oauth-protected-resource/mcp"', f'scope="{SCOPE}"']
        return {"WWW-Authenticate": "Bearer " + ", ".join(parts)}

    # ------------------------------------------------------------ panel: Settings -> Claude

    async def panel_list(self, request: Request, user: dict) -> dict:
        params = {"select": "id,user_kind,username,client_name,created_at,last_used_at,expires_at", "revoked_at": "is.null",
                  "expires_at": f"gt.{utc(now_utc())}", "order": "last_used_at.desc.nullslast"}
        if user["kind"] != "admin":
            params.update(user_kind="eq.manager", user_id=f"eq.{user['id']}")
        rows = await self.data.get("oauth_grants", params)
        return {"ok": True, "rows": [{"id": r["id"], "username": r.get("username"), "kind": r.get("user_kind"),
                                      "client": r.get("client_name"), "created_at": r.get("created_at"),
                                      "last_used_at": r.get("last_used_at")} for r in rows],
                "api_token": bool(self.api_token)}

    async def panel_revoke(self, request: Request, user: dict) -> dict:
        grant = await self.grant(request.path_params["id"])
        if not grant or (user["kind"] != "admin" and not (grant["user_kind"] == "manager" and grant["user_id"] == str(user["id"]))):
            raise ApiError("not_found", 404)
        await self.end(grant["id"])
        log.info("connection %s revoked in the panel by %s", grant["id"][:9], user["username"])
        return {"ok": True}
