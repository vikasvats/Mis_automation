"""Staff login for the internal platform.

* Accounts: username + password (stored only as an Argon2id hash) + role (admin / staff).
* Two-step code (TOTP, Google Authenticator): set up at the first login; required for everyone by default
  (REQUIRE_2FA=all | admin | none). A code can't be used twice.
* Sessions: the cookie holds a random 256-bit key (HttpOnly, SameSite=Lax, Secure over HTTPS); the database keeps
  only its SHA-256. Logged out after SESSION_IDLE_HOURS without use and after SESSION_MAX_DAYS in any case.
* Wrong passwords / codes: 5 in a row lock the account for 15 minutes; 30 from one IP in 15 minutes block that IP.
* Every login, failure, lock, logout and admin change goes to auth_log; every saving action to activity_log.

First admin (on the server):  python -m app.auth create-admin <username> ["Full Name"]
"""

from __future__ import annotations

import hashlib
import io
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.config import get_settings

PH = PasswordHasher()                       # Argon2id, library defaults (memory-hard)
COOKIE = "aee_session"
MAX_FAILS, LOCK_MINUTES = 5, 15             # per account AND computer: a stranger can't lock you out of your own PC
GLOBAL_MAX_FAILS = 20                       # per account from everywhere (many computers = an attack): locked for all
# per IP address, any usernames. 150 since moving day (2026-12-09): the whole office reaches app.aeeparts.in through
# ONE internet address, so 30 could block every office login on a busy first day; the per-account limits stay.
IP_MAX_FAILS, IP_WINDOW_MINUTES = 150, 15
BAD_EVENTS = ["login_bad", "totp_bad"]
RESET_EVENTS = ["login_ok", "unlocked", "password_reset"]   # wrong tries before these don't count any more
PENDING_MINUTES = 10                        # password OK, two-step code / setup still to do
MIN_PASSWORD = 10
ISSUER = "AEE Platform"
_DUMMY = PH.hash("not-a-password-" + secrets.token_hex(8))   # same work for unknown usernames (no timing hint)
_COMMON = {"password", "password1", "password123", "1234567890", "12345678910", "qwertyuiop", "aee12345678",
           "admin12345", "welcome123", "iloveyou12", "abcdefghij", "0987654321"}
USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,40}$")
# accounts: the Accounts page only ("entered in Tally"); warehouse: the warehouse page only (app/warehouse.py)
ROLES = ("admin", "staff", "accounts", "warehouse")


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def log_auth(conn, event: str, username: str = "", ip: str = "", detail: str = "") -> None:
    conn.execute("INSERT INTO auth_log (event, username, ip, detail) VALUES (%s, %s, %s, %s)",
                 (event, username[:60], ip[:64], detail[:300]))
    conn.commit()


# ---------------------------------------------------------------- passwords
def check_new_password(password: str, username: str = "") -> None:
    p = password or ""
    if len(p) < MIN_PASSWORD:
        raise AuthError(f"The password must be at least {MIN_PASSWORD} characters.")
    if len(p) > 200:
        raise AuthError("The password is too long.")
    if p.lower() in _COMMON or (username and username.lower() in p.lower()):
        raise AuthError("Choose a less easy password (not a common one, and not your username).")
    if len(set(p)) < 4:
        raise AuthError("Choose a password with more different characters.")


def hash_password(password: str) -> str:
    return PH.hash(password)


def verify_password(stored: str | None, password: str) -> bool:
    try:
        return PH.verify(stored or _DUMMY, password or "") and stored is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def temp_password() -> str:
    """A one-time password for a new user / a reset: readable, 12 characters (changed at the first login)."""
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    while True:
        p = "".join(secrets.choice(alphabet) for _ in range(12))
        if any(c.isdigit() for c in p) and any(c.isupper() for c in p) and any(c.islower() for c in p):
            return p


def needs_2fa(role: str) -> bool:
    if role == "warehouse":      # the user's decision of 2026-12-11: username + password (no prices, only "picked")
        return False
    mode = get_settings().require_2fa
    return mode == "all" or (mode == "admin" and role == "admin")


# ---------------------------------------------------------------- users (admin)
def _user_out(r: dict, locked: bool = False) -> dict[str, Any]:
    iso = lambda v: v.isoformat() if v else None  # noqa: E731
    return {"id": r["id"], "username": r["username"], "full_name": r["full_name"], "role": r["role"],
            "is_active": r["is_active"], "totp_enabled": r["totp_enabled"], "must_change_password": r["must_change_password"],
            "locked": locked, "created_at": iso(r["created_at"]),
            "created_by": r["created_by"], "last_login_at": iso(r["last_login_at"])}


def create_user(conn, username: str, full_name: str, role: str, by: str) -> tuple[dict[str, Any], str]:
    username = (username or "").strip().lower()
    if not USERNAME_RE.match(username):
        raise AuthError("Username: 3-40 characters, only a-z, 0-9, dot, dash or underscore (e.g. ramesh.k).")
    if role not in ROLES:
        raise AuthError("Role must be admin, staff, accounts or warehouse.")
    if conn.execute("SELECT 1 FROM users WHERE username = %s", (username,)).fetchone():
        conn.rollback()
        raise AuthError(f'The username "{username}" is taken.', 409)
    pw = temp_password()
    r = conn.execute("""INSERT INTO users (username, full_name, role, password_hash, must_change_password, created_by)
                        VALUES (%s, %s, %s, %s, true, %s) RETURNING *""",
                     (username, (full_name or "").strip()[:80], role, hash_password(pw), by)).fetchone()
    conn.commit()
    log_auth(conn, "user_created", username, detail=f"role {role}, by {by}")
    return _user_out(r), pw


def list_users(conn, q: str = "", limit: int = 500) -> list[dict[str, Any]]:
    like = f"%{q.strip().lower()}%"
    rows = conn.execute("""SELECT * FROM users WHERE lower(username) LIKE %s OR lower(full_name) LIKE %s
                           ORDER BY is_active DESC, role, username LIMIT %s""", (like, like, limit)).fetchall()
    conn.commit()
    locked = locked_usernames(conn)
    return [_user_out(r, r["username"] in locked) for r in rows]


def get_user(conn, user_id: int) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM users WHERE id = %s", (user_id,)).fetchone()
    conn.commit()
    if not r:
        raise AuthError("No such user.", 404)
    return r


def update_user(conn, user_id: int, by: dict[str, Any], full_name: str | None = None, role: str | None = None,
                active: bool | None = None) -> dict[str, Any]:
    u = get_user(conn, user_id)
    if role is not None and role not in ROLES:
        raise AuthError("Role must be admin, staff, accounts or warehouse.")
    demote = role is not None and role != "admin"
    if user_id == by["id"] and (demote or active is False):
        raise AuthError("You can't remove your own admin rights or disable yourself (another admin can).")
    if (demote or active is False) and u["role"] == "admin" and u["is_active"]:
        others = conn.execute("SELECT count(*) AS n FROM users WHERE role = 'admin' AND is_active AND id <> %s",
                              (user_id,)).fetchone()["n"]
        if not others:
            conn.rollback()
            raise AuthError("This is the last active admin: make someone else admin first.")
    r = conn.execute("""UPDATE users SET full_name = COALESCE(%s, full_name), role = COALESCE(%s, role),
                        is_active = COALESCE(%s, is_active),
                        locked_until = CASE WHEN %s IS TRUE THEN NULL ELSE locked_until END,
                        failed_count = CASE WHEN %s IS TRUE THEN 0 ELSE failed_count END
                        WHERE id = %s RETURNING *""",
                     ((full_name or "").strip()[:80] if full_name is not None else None, role, active, active, active,
                      user_id)).fetchone()
    if active is False or (role and role != u["role"]):
        conn.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))   # takes effect at once
    conn.commit()
    changes = ", ".join(x for x in (f"role {role}" if role else "", "disabled" if active is False else "",
                                    "enabled" if active is True else "", "name" if full_name is not None else "") if x)
    log_auth(conn, "user_changed", u["username"], detail=f"{changes} by {by['username']}")
    return _user_out(r)


def reset_password(conn, user_id: int, by: str) -> str:
    u = get_user(conn, user_id)
    pw = temp_password()
    conn.execute("""UPDATE users SET password_hash = %s, must_change_password = true, failed_count = 0, locked_until = NULL
                    WHERE id = %s""", (hash_password(pw), user_id))
    conn.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
    conn.commit()
    log_auth(conn, "password_reset", u["username"], detail=f"by {by}")
    return pw


def reset_2fa(conn, user_id: int, by: str) -> None:
    u = get_user(conn, user_id)
    conn.execute("UPDATE users SET totp_secret = NULL, totp_enabled = false, totp_last_step = NULL WHERE id = %s", (user_id,))
    conn.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
    conn.commit()
    log_auth(conn, "2fa_reset", u["username"], detail=f"by {by}")


def logout_user(conn, user_id: int, by: str) -> int:
    u = get_user(conn, user_id)
    n = conn.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,)).rowcount
    conn.commit()
    log_auth(conn, "logged_out_everywhere", u["username"], detail=f"by {by}, {n} session(s)")
    return n


# ---------------------------------------------------------------- sessions
def _new_session(conn, user_id: int, stage: str, ip: str, ua: str) -> str:
    s = get_settings()
    token = secrets.token_urlsafe(32)
    life = timedelta(minutes=PENDING_MINUTES) if stage != "ok" else timedelta(days=s.session_max_days)
    conn.execute("""INSERT INTO sessions (token_hash, user_id, stage, expires_at, ip, user_agent)
                    VALUES (%s, %s, %s, %s, %s, %s)""",
                 (_hash_token(token), user_id, stage, _now() + life, ip[:64], (ua or "")[:200]))
    conn.execute("DELETE FROM sessions WHERE expires_at < now()")   # tidy up old ones
    conn.commit()
    return token


def get_session(conn, token: str | None, touch: bool = True) -> dict[str, Any] | None:
    """The session and its user, or None (unknown, expired, idle too long, user disabled).
    touch=False: a request the page made by itself (auto-refresh, no one at the keyboard) doesn't count as activity,
    so a PC left open is still logged out after SESSION_IDLE_HOURS."""
    if not token or len(token) > 100:
        return None
    s = get_settings()
    r = conn.execute("""SELECT s.token_hash, s.stage, s.created_at, s.last_seen_at, s.expires_at,
                               u.id, u.username, u.full_name, u.role, u.is_active, u.must_change_password,
                               u.totp_enabled
                        FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = %s""",
                     (_hash_token(token),)).fetchone()
    now = _now()
    if not r or not r["is_active"] or r["expires_at"] < now or \
            (r["stage"] == "ok" and r["last_seen_at"] + timedelta(hours=s.session_idle_hours) < now):
        if r:
            conn.execute("DELETE FROM sessions WHERE token_hash = %s", (r["token_hash"],))
        conn.commit()
        return None
    if touch and (now - r["last_seen_at"]).total_seconds() > 60:   # at most one write a minute per session
        conn.execute("UPDATE sessions SET last_seen_at = now() WHERE token_hash = %s", (r["token_hash"],))
    conn.commit()
    return r


def end_session(conn, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM sessions WHERE token_hash = %s", (_hash_token(token),))
        conn.commit()


def _ip_blocked(conn, ip: str) -> bool:
    n = conn.execute("""SELECT count(*) AS n FROM auth_log WHERE ip = %s AND event IN ('login_bad', 'totp_bad')
                        AND at > now() - %s * interval '1 minute'""", (ip, IP_WINDOW_MINUTES)).fetchone()["n"]
    conn.commit()
    return n >= IP_MAX_FAILS


def _fail_counts(conn, username: str, ip: str) -> tuple[int, int]:
    """Wrong passwords / codes for this account in the last LOCK_MINUTES, since its last good login, unlock or reset:
    (from this computer, from everywhere)."""
    r = conn.execute("""
        WITH c AS (SELECT greatest(now() - %(m)s * interval '1 minute',
                                   coalesce((SELECT max(at) FROM auth_log WHERE username = %(u)s AND event = ANY(%(reset)s)),
                                            '-infinity'::timestamptz)) AS t)
        SELECT count(*) FILTER (WHERE a.ip = %(ip)s) AS mine, count(*) AS total
        FROM auth_log a, c WHERE a.username = %(u)s AND a.event = ANY(%(bad)s) AND a.at > c.t""",
                     {"m": LOCK_MINUTES, "u": username, "ip": ip, "reset": RESET_EVENTS, "bad": BAD_EVENTS}).fetchone()
    conn.commit()
    return r["mine"], r["total"]


def lock_message(conn, username: str, ip: str) -> str | None:
    """None, or why this account can't log in from this computer right now."""
    mine, total = _fail_counts(conn, username, ip)
    if mine >= MAX_FAILS:
        return (f"Too many wrong tries: this account is locked on this computer for {LOCK_MINUTES} minutes. "
                "An admin can unlock it.")
    if total >= GLOBAL_MAX_FAILS:
        return (f"Too many wrong tries from different places: this account is locked for {LOCK_MINUTES} minutes. "
                "An admin can unlock it.")
    return None


def _failed(conn, u: dict, ip: str, event: str) -> None:
    log_auth(conn, event, u["username"], ip)
    mine, total = _fail_counts(conn, u["username"], ip)
    if mine == MAX_FAILS:
        log_auth(conn, "locked", u["username"], ip, f"{MAX_FAILS} wrong tries from this computer: locked {LOCK_MINUTES} minutes")
    elif total == GLOBAL_MAX_FAILS:
        log_auth(conn, "locked", u["username"], ip, f"{GLOBAL_MAX_FAILS} wrong tries from different places: locked everywhere")


def locked_usernames(conn) -> set[str]:
    rows = conn.execute("""
        SELECT username, max(n) AS worst, sum(n) AS total FROM (
            SELECT a.username, a.ip, count(*) AS n FROM auth_log a
            WHERE a.event = ANY(%(bad)s) AND a.at > greatest(now() - %(m)s * interval '1 minute',
                  coalesce((SELECT max(r.at) FROM auth_log r WHERE r.username = a.username AND r.event = ANY(%(reset)s)),
                           '-infinity'::timestamptz))
            GROUP BY a.username, a.ip) x GROUP BY username""",
                        {"bad": BAD_EVENTS, "m": LOCK_MINUTES, "reset": RESET_EVENTS}).fetchall()
    conn.commit()
    return {r["username"] for r in rows if r["worst"] >= MAX_FAILS or r["total"] >= GLOBAL_MAX_FAILS}


def unlock_user(conn, user_id: int, by: str) -> None:
    u = get_user(conn, user_id)
    log_auth(conn, "unlocked", u["username"], detail=f"by {by}")


def _stage_for(u: dict) -> str:
    if u["must_change_password"] or (needs_2fa(u["role"]) and not u["totp_enabled"]):
        return "setup"
    return "totp" if u["totp_enabled"] else "ok"


def login(conn, username: str, password: str, ip: str, ua: str) -> tuple[str, str]:
    """(session token, stage). stage: ok / totp (code next) / setup (new password and/or two-step setup next)."""
    if _ip_blocked(conn, ip):
        log_auth(conn, "ip_blocked", (username or "")[:60], ip)
        raise AuthError("Too many wrong tries from this network. Wait 15 minutes.", 429)
    name = (username or "").strip().lower()
    u = conn.execute("SELECT * FROM users WHERE username = %s", (name,)).fetchone()
    conn.commit()
    if not u or not u["is_active"]:
        verify_password(None, password)             # same time as a real check
        log_auth(conn, "login_bad", name, ip, "unknown or disabled user")
        raise AuthError("Wrong username or password.", 401)
    locked = lock_message(conn, name, ip)
    if locked:
        log_auth(conn, "login_while_locked", name, ip)
        raise AuthError(locked, 423)
    if not verify_password(u["password_hash"], password):
        _failed(conn, u, ip, "login_bad")
        raise AuthError("Wrong username or password.", 401)
    if PH.check_needs_rehash(u["password_hash"]):
        conn.execute("UPDATE users SET password_hash = %s WHERE id = %s", (hash_password(password), u["id"]))
    stage = _stage_for(u)
    conn.execute("UPDATE users SET failed_count = 0, locked_until = NULL WHERE id = %s", (u["id"],))
    if stage == "ok":
        conn.execute("UPDATE users SET last_login_at = now() WHERE id = %s", (u["id"],))
    conn.commit()
    log_auth(conn, "login_ok" if stage == "ok" else "password_ok", name, ip, "" if stage == "ok" else f"next: {stage}")
    return _new_session(conn, u["id"], stage, ip, ua), stage


def _promote(conn, sess: dict, ip: str, ua: str) -> str:
    """Pending session -> a full one (a NEW key, so a key seen before the code was typed is worthless)."""
    conn.execute("DELETE FROM sessions WHERE token_hash = %s", (sess["token_hash"],))
    conn.execute("UPDATE users SET last_login_at = now() WHERE id = %s", (sess["id"],))
    conn.commit()
    log_auth(conn, "login_ok", sess["username"], ip)
    return _new_session(conn, sess["id"], "ok", ip, ua)


def _totp_ok(conn, user_id: int, secret: str, code: str) -> bool:
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"\d{6}", code) or not secret:
        return False
    totp = pyotp.TOTP(secret)
    now = int(_now().timestamp())
    last = conn.execute("SELECT totp_last_step FROM users WHERE id = %s", (user_id,)).fetchone()["totp_last_step"]
    for drift in (0, -1, 1):                        # 30 s either side for a slightly wrong phone clock
        step = now // 30 + drift
        if secrets.compare_digest(totp.at(step * 30), code) and (last is None or step > last):
            conn.execute("UPDATE users SET totp_last_step = %s WHERE id = %s", (step, user_id))
            conn.commit()
            return True
    conn.commit()
    return False


def verify_totp(conn, sess: dict, code: str, ip: str, ua: str) -> str:
    if sess["stage"] != "totp":
        raise AuthError("No code is needed now.", 409)
    u = conn.execute("SELECT * FROM users WHERE id = %s", (sess["id"],)).fetchone()
    conn.commit()
    locked = lock_message(conn, u["username"], ip)
    if locked:
        raise AuthError(locked, 423)
    if _ip_blocked(conn, ip):
        raise AuthError("Too many wrong tries from this network. Wait 15 minutes.", 429)
    if not _totp_ok(conn, u["id"], u["totp_secret"], code):
        _failed(conn, u, ip, "totp_bad")
        raise AuthError("Wrong or old code. Type the 6 digits shown now in Google Authenticator.", 401)
    conn.execute("UPDATE users SET failed_count = 0 WHERE id = %s", (u["id"],))
    conn.commit()
    return _promote(conn, sess, ip, ua)


def setup_info(conn, sess: dict) -> dict[str, Any]:
    """What the first-login screen must ask: a new password and/or the two-step setup (QR to scan)."""
    if sess["stage"] != "setup":
        raise AuthError("Nothing to set up.", 409)
    u = conn.execute("SELECT * FROM users WHERE id = %s", (sess["id"],)).fetchone()
    need_totp = needs_2fa(u["role"]) and not u["totp_enabled"]
    # need_code: Google Authenticator is ALREADY set up (e.g. after a password reset): its code is asked too, or a
    # one-time password alone would be a full login
    out = {"username": u["username"], "full_name": u["full_name"], "need_password": u["must_change_password"],
           "need_totp": need_totp, "need_code": bool(u["totp_enabled"])}
    if need_totp:
        secret = u["totp_secret"]
        if not secret:                               # one secret until it is confirmed (the QR stays the same)
            secret = pyotp.random_base32()
            conn.execute("UPDATE users SET totp_secret = %s WHERE id = %s", (secret, u["id"]))
        uri = pyotp.TOTP(secret).provisioning_uri(name=u["username"], issuer_name=ISSUER)
        out.update(secret=secret, qr_svg=_qr_svg(uri))
    conn.commit()
    return out


def finish_setup(conn, sess: dict, new_password: str | None, code: str | None, ip: str, ua: str) -> str:
    if sess["stage"] != "setup":
        raise AuthError("Nothing to set up.", 409)
    u = conn.execute("SELECT * FROM users WHERE id = %s", (sess["id"],)).fetchone()
    conn.commit()
    locked = lock_message(conn, u["username"], ip)
    if locked:
        raise AuthError(locked, 423)
    if _ip_blocked(conn, ip):
        raise AuthError("Too many wrong tries from this network. Wait 15 minutes.", 429)
    if u["must_change_password"]:
        check_new_password(new_password or "", u["username"])
        if verify_password(u["password_hash"], new_password or ""):
            raise AuthError("Choose a new password, not the one you were given.")
    # Google Authenticator already set up (a password reset): the one-time password is NOT enough, the code is needed
    if u["totp_enabled"] and not _totp_ok(conn, u["id"], u["totp_secret"], code or ""):
        _failed(conn, u, ip, "totp_bad")
        raise AuthError("Wrong or old code. Type the 6 digits shown now in Google Authenticator.", 401)
    need_totp = needs_2fa(u["role"]) and not u["totp_enabled"]
    if need_totp and not _totp_ok(conn, u["id"], u["totp_secret"], code or ""):
        _failed(conn, u, ip, "totp_bad")
        raise AuthError("That code is not right. Scan the QR again and type the 6 digits shown now.", 401)
    if u["must_change_password"]:
        conn.execute("UPDATE users SET password_hash = %s, must_change_password = false WHERE id = %s",
                     (hash_password(new_password), u["id"]))
        log_auth(conn, "password_changed", u["username"], ip, "first login")
    if need_totp:
        conn.execute("UPDATE users SET totp_enabled = true WHERE id = %s", (u["id"],))
        log_auth(conn, "2fa_enabled", u["username"], ip)
    conn.execute("UPDATE users SET failed_count = 0 WHERE id = %s", (u["id"],))
    conn.commit()
    return _promote(conn, sess, ip, ua)


def change_password(conn, sess: dict, old: str, new: str, ip: str) -> None:
    u = conn.execute("SELECT * FROM users WHERE id = %s", (sess["id"],)).fetchone()
    conn.commit()
    locked = lock_message(conn, u["username"], ip)      # no endless guessing of the current password from a session
    if locked:
        raise AuthError(locked, 423)
    if not verify_password(u["password_hash"], old):
        _failed(conn, u, ip, "login_bad")
        raise AuthError("Your current password is not right.", 401)
    check_new_password(new, u["username"])
    if old == new:
        raise AuthError("The new password must be different.")
    conn.execute("UPDATE users SET password_hash = %s, failed_count = 0 WHERE id = %s", (hash_password(new), u["id"]))
    conn.execute("DELETE FROM sessions WHERE user_id = %s AND token_hash <> %s", (u["id"], sess["token_hash"]))
    conn.commit()
    log_auth(conn, "password_changed", u["username"], ip, "other sessions logged out")


def _qr_svg(data: str) -> str:
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode()


def log_activity(conn, username: str, method: str, path: str, status: int, ms: int, ip: str) -> None:
    conn.execute("INSERT INTO activity_log (username, method, path, status, ms, ip) VALUES (%s, %s, %s, %s, %s, %s)",
                 (username, method, path[:300], status, ms, ip[:64]))
    conn.commit()


# the words the Users page shows for each event (so the filter finds what is on the screen, e.g. "wrong")
EVENT_LABELS = {"login_ok": "Logged in", "login_bad": "Wrong password", "totp_bad": "Wrong code", "locked": "Locked",
                "password_ok": "Password OK (code next)", "logout": "Logged out", "password_changed": "Password changed",
                "2fa_enabled": "2-step set up", "user_created": "User added", "user_changed": "User changed",
                "password_reset": "Password reset", "2fa_reset": "2-step reset", "logged_out_everywhere": "Logged out everywhere",
                "ip_blocked": "Network blocked", "unlocked": "Unlocked", "login_while_locked": "Tried while locked"}


def read_log(conn, kind: str, q: str = "", limit: int = 300) -> list[dict[str, Any]]:
    q = q.strip().lower()
    like = f"%{q}%"
    if kind == "activity":
        rows = conn.execute("""SELECT at, username, method, path, status, ip FROM activity_log
                               WHERE lower(username) LIKE %s OR lower(path) LIKE %s OR ip LIKE %s
                               ORDER BY at DESC LIMIT %s""", (like, like, like, limit)).fetchall()
    else:
        events = [e for e, label in EVENT_LABELS.items() if q and q in label.lower()]
        rows = conn.execute("""SELECT at, username, event, ip, detail FROM auth_log
                               WHERE lower(username) LIKE %s OR event LIKE %s OR event = ANY(%s) OR ip LIKE %s
                                     OR lower(detail) LIKE %s
                               ORDER BY at DESC LIMIT %s""", (like, like, events, like, like, limit)).fetchall()
    conn.commit()
    return [{**r, "at": r["at"].isoformat()} for r in rows]


# ---------------------------------------------------------------- command line: the first admin
def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] != "create-admin":
        print('Usage: python -m app.auth create-admin <username> ["Full Name"]')
        return 2
    from app.db import connect
    from app.migrate import migrate
    with connect() as conn:
        migrate(conn)
        user, pw = create_user(conn, argv[1], argv[2] if len(argv) > 2 else "", "admin", "command line")
    print(f"Admin '{user['username']}' created. One-time password: {pw}")
    print("Log in with it: you will choose your own password and set up Google Authenticator.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
