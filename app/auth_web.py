"""Staff login on the web side: the gatekeeper in front of every page and action, the /auth/* and /admin/* endpoints.

Gatekeeper (every request):
  * public: the login page, /auth/login, /health, the live picklist links (/live-picklist/<secret>, GET only)
  * a half-finished login (password OK, code / setup still to do) may only use /auth/totp, /auth/setup, /auth/logout
  * everything else needs a full login; pages redirect to /login, API calls get 401
  * actions that change something must come from this site's own pages (Origin / Referer check, against CSRF)
  * ADMIN_ONLY actions need the admin role
  * every action that changes something is written to activity_log with the user's name
AUTH_REQUIRED=off (automated tests only) lets everything through.
"""

from __future__ import annotations

import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app import auth, picklist_link, warehouse
from app.config import get_settings
from app.picklist_link import PUBLIC_PATH

STATIC_DIR = Path(__file__).parent / "static"
PUBLIC = {"/login", "/auth/login", "/health"}
HALF_LOGIN = {"/auth/totp", "/auth/setup", "/auth/logout", "/auth/me"}
# Actions only an admin may do (method, path pattern). Everything under /admin/ is admin-only too.
ADMIN_ONLY = [("POST", re.compile(r"^/orders/\d+/delete-platform$")), ("POST", re.compile(r"^/dashboard/decision$")),
              ("POST", re.compile(r"^/import(/csv)?$")), ("POST", re.compile(r"^/parts/approve$")),
              ("POST", re.compile(r"^/bom/import$")), ("POST", re.compile(r"^/quotations/\d+/(approve|return|reopen)$")),
              ("POST", re.compile(r"^/pricelists/(preview|save|remove)$")),
              ("POST", re.compile(r"^/aee/(rules/\d+/(approve|reject)|aliases/forget)$"))]
# Another program (e.g. Supplier Hub) may call these with the X-Service-Token header (SERVICE_TOKEN in .env).
SERVICE_PATHS = {"/invoices/extract", "/documents/extract-text", "/parts/suggest", "/products/search",
                 "/products/search/bulk"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# what an Accounts login may open besides /accounts/... (the page itself, its own login actions, the "as of" time)
ACCOUNTS_PATHS = {"/", "/auth/me", "/auth/logout", "/auth/password", "/auth/logout-all", "/auth/totp", "/auth/setup",
                  "/sync/status", "/edits/purchase-invoice", "/edits/purchase-price", "/edits/undo"}
# what a Warehouse login may open besides /warehouse... (app/warehouse.py)
WAREHOUSE_PATHS = {"/auth/me", "/auth/logout", "/auth/password", "/auth/totp", "/auth/setup"}
# POSTs that only read (search, stock figures, reading a document): not written to the "who saved what" log
READ_ONLY_POSTS = {"/products/stock", "/products/search/bulk", "/match", "/documents/extract-text",
                   "/invoices/extract", "/parts/suggest", "/purchase/reload", "/quotation/prices",
                   "/quotation/client-parts", "/quotation/link-candidates", "/pricelists/preview",
                   "/products/extract", "/orders/delete/preview", "/purchase/change/preview",
                   "/dispatch/change/preview", "/orders/read-sheet", "/picklist/plan"}
# READ_ONLY=yes (a test copy): these POSTs still work - the reading ones above, and refreshing from the sheets
# (Refresh stock & products, Read the BOM sheet), which only copies the sheets into this platform.
TEST_COPY_POSTS = READ_ONLY_POSTS | {"/sync/now", "/bom/read"}
READ_ONLY_MSG = ("This is the TEST copy of the platform: saving is switched off until moving day. "
                 "Nothing was saved. Use the office platform for real work.")


def client_ip(request: Request) -> str:
    if get_settings().trust_proxy:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "")[:64]


def _https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    return get_settings().trust_proxy and request.headers.get("x-forwarded-proto", "").lower() == "https"


def _same_origin(request: Request) -> bool:
    """A browser sends Origin (or at least Referer) with a POST; it must be this site. No header at all = not a
    browser (curl, the tests): those carry no stolen cookie, so it is allowed."""
    host = (request.headers.get("host") or "").lower()
    for h in ("origin", "referer"):
        v = request.headers.get(h)
        if v:
            return urlsplit(v).netloc.lower() == host
    return True


def _set_cookie(request: Request, response: Response, token: str, stage: str) -> None:
    s = get_settings()
    secure = s.cookie_secure == "on" or (s.cookie_secure == "auto" and _https(request))
    response.set_cookie(auth.COOKIE, token, httponly=True, samesite="lax", secure=secure, path="/",
                        max_age=int(s.session_max_days * 86400) if stage == "ok" else None)


def _security_headers(request: Request, response: Response) -> Response:
    h = response.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if _https(request):
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def _deny(request: Request, status: int, msg: str) -> Response:
    if request.method == "GET" and request.url.path in ("/", "/warehouse"):
        return RedirectResponse("/login", status_code=303)
    return JSONResponse({"detail": msg}, status_code=status)


def _connect():
    from app.db import connect
    return connect()


def _lookup(token: str | None, touch: bool = True):
    with _connect() as conn:
        return auth.get_session(conn, token, touch)


def _log_activity(username: str, method: str, path: str, status: int, ms: int, ip: str) -> None:
    try:
        with _connect() as conn:
            auth.log_activity(conn, username, method, path, status, ms, ip)
    except Exception:   # the log must never break the action itself
        pass


class LoginIn(BaseModel):
    username: str = Field(max_length=60)
    password: str = Field(max_length=200)


class CodeIn(BaseModel):
    code: str = Field(max_length=20)


class SetupIn(BaseModel):
    new_password: str | None = Field(default=None, max_length=200)
    code: str | None = Field(default=None, max_length=20)


class PasswordIn(BaseModel):
    old_password: str = Field(max_length=200)
    new_password: str = Field(max_length=200)


class NewUserIn(BaseModel):
    username: str = Field(max_length=40)
    full_name: str = Field(default="", max_length=80)
    role: str = Field(default="staff", max_length=10)   # admin / staff / accounts / warehouse
    warehouses: list[int] = Field(default_factory=list, max_length=50)   # role warehouse: where they work


class WarehouseIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    codes: str | None = Field(default=None, max_length=300)
    active: bool | None = None


class AssignIn(BaseModel):
    warehouses: list[int] = Field(max_length=50)


class UserChangeIn(BaseModel):
    full_name: str | None = Field(default=None, max_length=80)
    role: str | None = Field(default=None, max_length=10)
    active: bool | None = None


def install(app: FastAPI) -> None:
    @app.middleware("http")
    async def gatekeeper(request: Request, call_next):
        s = get_settings()
        path, method = request.url.path, request.method
        request.state.user = None
        # READ_ONLY=yes (the test copy): only logging in, reading and searching; every save is refused, whoever asks
        if s.read_only and method not in SAFE_METHODS and not path.startswith("/auth/") and path not in TEST_COPY_POSTS:
            return _security_headers(request, JSONResponse({"detail": READ_ONLY_MSG}, 423))
        if not s.auth_required:
            return await call_next(request)
        # the live picklist links (office / godown) open from WhatsApp without a login: reading only
        if path in PUBLIC or (method in ("GET", "HEAD") and PUBLIC_PATH.match(path)):
            return _security_headers(request, await call_next(request))
        if s.service_token and path in SERVICE_PATHS and secrets.compare_digest(
                request.headers.get("x-service-token", ""), s.service_token):
            return _security_headers(request, await call_next(request))
        if method not in SAFE_METHODS and not _same_origin(request):
            return JSONResponse({"detail": "Refused: this action did not come from the platform's own page."}, 403)
        # X-Auto: 1 = the page asked by itself (auto-refresh, nobody typing or clicking): not "activity"
        sess = await run_in_threadpool(_lookup, request.cookies.get(auth.COOKIE), request.headers.get("x-auto") != "1")
        if not sess:
            return _security_headers(request, _deny(request, 401, "Please log in."))
        if sess["stage"] != "ok" and path not in HALF_LOGIN:
            return _security_headers(request, _deny(request, 401, "Finish logging in first."))
        request.state.user = sess
        if path.startswith("/admin/") or any(m == method and p.match(path) for m, p in ADMIN_ONLY):
            if sess["role"] != "admin":
                return JSONResponse({"detail": "Only an admin can do this."}, 403)
        # the Accounts role sees ONLY the Accounts page; the Accounts page is for accounts + admin
        if sess["role"] == "accounts" and not (path in ACCOUNTS_PATHS or path.startswith("/accounts/")):
            return JSONResponse({"detail": "Your login is for the Accounts page only."}, 403)
        # the Warehouse role sees ONLY the warehouse page; that page is for warehouse staff + admins
        if sess["role"] == "warehouse" and not (path in WAREHOUSE_PATHS or path == "/warehouse" or path.startswith("/warehouse/")):
            if method == "GET" and path == "/":
                return _security_headers(request, RedirectResponse("/warehouse", status_code=303))
            return JSONResponse({"detail": "Your login is for the warehouse page only."}, 403)
        if (path == "/warehouse" or path.startswith("/warehouse/")) and sess["role"] not in ("admin", "warehouse"):
            if method == "GET" and path == "/warehouse":
                return _security_headers(request, RedirectResponse("/", status_code=303))
            return JSONResponse({"detail": "This page is for warehouse staff and admins."}, 403)
        if path.startswith("/accounts/") and sess["role"] not in ("admin", "accounts"):
            return JSONResponse({"detail": "The Accounts page is for the accountant (Accounts role) and admins."}, 403)
        t0 = time.monotonic()
        response = await call_next(request)
        if method not in SAFE_METHODS and not path.startswith("/auth/") and path not in READ_ONLY_POSTS:
            await run_in_threadpool(_log_activity, sess["username"], method, path, response.status_code,
                                    int((time.monotonic() - t0) * 1000), client_ip(request))
        return _security_headers(request, response)

    # ---------------------------------------------------------------- pages
    @app.get("/login", include_in_schema=False)
    def login_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "login.html", headers={"Cache-Control": "no-cache"})

    # ---------------------------------------------------------------- login steps
    def _err(exc: auth.AuthError):
        raise HTTPException(status_code=exc.status_code, detail=str(exc))

    def _sess(request: Request):
        sess = request.state.user
        if sess is None:
            sess = _lookup(request.cookies.get(auth.COOKIE))
        if not sess:
            raise HTTPException(status_code=401, detail="Please log in.")
        return sess

    @app.post("/auth/login")
    def auth_login(body: LoginIn, request: Request, response: Response) -> dict:
        try:
            with _connect() as conn:
                token, stage = auth.login(conn, body.username, body.password, client_ip(request),
                                          request.headers.get("user-agent", ""))
        except auth.AuthError as exc:
            _err(exc)
        _set_cookie(request, response, token, stage)
        return {"stage": stage}

    @app.post("/auth/totp")
    def auth_totp(body: CodeIn, request: Request, response: Response) -> dict:
        sess = _sess(request)
        try:
            with _connect() as conn:
                token = auth.verify_totp(conn, sess, body.code, client_ip(request), request.headers.get("user-agent", ""))
        except auth.AuthError as exc:
            _err(exc)
        _set_cookie(request, response, token, "ok")
        return {"stage": "ok"}

    @app.get("/auth/setup")
    def auth_setup_info(request: Request) -> dict:
        sess = _sess(request)
        try:
            with _connect() as conn:
                return auth.setup_info(conn, sess)
        except auth.AuthError as exc:
            _err(exc)

    @app.post("/auth/setup")
    def auth_setup(body: SetupIn, request: Request, response: Response) -> dict:
        sess = _sess(request)
        try:
            with _connect() as conn:
                token = auth.finish_setup(conn, sess, body.new_password, body.code, client_ip(request),
                                          request.headers.get("user-agent", ""))
        except auth.AuthError as exc:
            _err(exc)
        _set_cookie(request, response, token, "ok")
        return {"stage": "ok"}

    @app.post("/auth/logout")
    def auth_logout(request: Request, response: Response) -> dict:
        token = request.cookies.get(auth.COOKIE)
        sess = request.state.user
        with _connect() as conn:
            auth.end_session(conn, token)
            if sess:
                auth.log_auth(conn, "logout", sess["username"], client_ip(request))
        response.delete_cookie(auth.COOKIE, path="/")
        return {"ok": True}

    @app.get("/auth/me")
    def auth_me(request: Request) -> dict:
        s = get_settings()
        if not s.auth_required:
            return {"auth": False, "read_only": s.read_only}
        sess = _sess(request)
        return {"auth": True, "username": sess["username"], "full_name": sess["full_name"], "role": sess["role"],
                "stage": sess["stage"], "read_only": s.read_only}

    @app.post("/auth/password")
    def auth_password(body: PasswordIn, request: Request) -> dict:
        sess = _sess(request)
        try:
            with _connect() as conn:
                auth.change_password(conn, sess, body.old_password, body.new_password, client_ip(request))
        except auth.AuthError as exc:
            _err(exc)
        return {"ok": True}

    @app.post("/auth/logout-all")
    def auth_logout_all(request: Request) -> dict:
        sess = _sess(request)
        with _connect() as conn:
            n = auth.logout_user(conn, sess["id"], sess["username"])
        return {"sessions": n}

    # ---------------------------------------------------------------- admin
    def _admin(request: Request) -> dict:
        sess = request.state.user
        if sess is None and not get_settings().auth_required:
            return {"id": 0, "username": "(no login)", "role": "admin"}
        if not sess or sess["role"] != "admin":
            raise HTTPException(status_code=403, detail="Only an admin can do this.")
        return sess

    @app.get("/admin/users")
    def admin_users(request: Request, q: str = "") -> dict:
        _admin(request)
        with _connect() as conn:
            mine = warehouse.assigned(conn)
            return {"users": [{**u, "warehouses": mine.get(u["id"], [])} for u in auth.list_users(conn, q[:60])],
                    "warehouses": warehouse.listing(conn), "share": picklist_link.share_path(conn)}

    @app.post("/admin/users")
    def admin_add_user(body: NewUserIn, request: Request) -> dict:
        me = _admin(request)
        try:
            with _connect() as conn:
                if body.role == "warehouse" and not body.warehouses:
                    raise auth.AuthError("Tick the warehouse this person works in.")
                user, pw = auth.create_user(conn, body.username, body.full_name, body.role, me["username"])
                if body.role == "warehouse":
                    warehouse.assign(conn, user["id"], body.warehouses)
        except auth.AuthError as exc:
            _err(exc)
        return {"user": user, "temp_password": pw}

    @app.post("/admin/users/{user_id}")
    def admin_change_user(user_id: int, body: UserChangeIn, request: Request) -> dict:
        me = _admin(request)
        try:
            with _connect() as conn:
                return {"user": auth.update_user(conn, user_id, me, body.full_name, body.role, body.active)}
        except auth.AuthError as exc:
            _err(exc)

    @app.post("/admin/users/{user_id}/warehouses")
    def admin_assign(user_id: int, body: AssignIn, request: Request) -> dict:
        me = _admin(request)
        try:
            with _connect() as conn:
                u = auth.get_user(conn, user_id)
                warehouse.assign(conn, user_id, body.warehouses)
                auth.log_auth(conn, "user_changed", u["username"], detail=f"warehouses by {me['username']}")
        except auth.AuthError as exc:
            _err(exc)
        return {"ok": True}

    @app.post("/admin/warehouses")
    def admin_add_warehouse(body: WarehouseIn, request: Request) -> dict:
        me = _admin(request)
        try:
            with _connect() as conn:
                warehouse.add(conn, body.name, body.codes, me["username"])
                return {"warehouses": warehouse.listing(conn)}
        except auth.AuthError as exc:
            _err(exc)

    @app.post("/admin/warehouses/{wid}")
    def admin_change_warehouse(wid: int, body: WarehouseIn, request: Request) -> dict:
        _admin(request)
        try:
            with _connect() as conn:
                warehouse.change(conn, wid, body.name, body.codes, body.active)
                return {"warehouses": warehouse.listing(conn)}
        except auth.AuthError as exc:
            _err(exc)

    @app.post("/admin/picklist-share/new-link")
    def admin_share_link(request: Request) -> dict:
        from app.picklist_link import new_share, share_path
        me = _admin(request)
        with _connect() as conn:
            new_share(conn, me["username"])
            return {"all": share_path(conn)}

    @app.post("/admin/warehouses/{wid}/new-link")
    def admin_warehouse_link(wid: int, request: Request) -> dict:
        _admin(request)
        try:
            with _connect() as conn:
                warehouse.new_link(conn, wid)
                return {"warehouses": warehouse.listing(conn)}
        except auth.AuthError as exc:
            _err(exc)

    def _not_self(me: dict, user_id: int, what: str) -> None:
        # resetting your OWN password from the Users page logged the admin out with a password shown only once
        if me.get("id") == user_id:
            raise HTTPException(status_code=400, detail=f"You can't {what} your own account here: use Change password "
                                                        "(☻ menu at the bottom of the sidebar). Another admin can reset it.")

    @app.post("/admin/users/{user_id}/reset-password")
    def admin_reset_password(user_id: int, request: Request) -> dict:
        me = _admin(request)
        _not_self(me, user_id, "reset the password of")
        try:
            with _connect() as conn:
                return {"temp_password": auth.reset_password(conn, user_id, me["username"])}
        except auth.AuthError as exc:
            _err(exc)

    @app.post("/admin/users/{user_id}/reset-2fa")
    def admin_reset_2fa(user_id: int, request: Request) -> dict:
        me = _admin(request)
        _not_self(me, user_id, "reset the two-step code of")
        try:
            with _connect() as conn:
                auth.reset_2fa(conn, user_id, me["username"])
        except auth.AuthError as exc:
            _err(exc)
        return {"ok": True}

    @app.post("/admin/users/{user_id}/unlock")
    def admin_unlock(user_id: int, request: Request) -> dict:
        me = _admin(request)
        try:
            with _connect() as conn:
                auth.unlock_user(conn, user_id, me["username"])
        except auth.AuthError as exc:
            _err(exc)
        return {"ok": True}

    @app.post("/admin/users/{user_id}/logout")
    def admin_logout_user(user_id: int, request: Request) -> dict:
        me = _admin(request)
        try:
            with _connect() as conn:
                return {"sessions": auth.logout_user(conn, user_id, me["username"])}
        except auth.AuthError as exc:
            _err(exc)

    @app.get("/admin/log")
    def admin_log(request: Request, kind: str = "auth", q: str = "") -> dict:
        _admin(request)
        with _connect() as conn:
            return {"rows": auth.read_log(conn, "activity" if kind == "activity" else "auth", q[:60]),
                    "labels": auth.EVENT_LABELS}
