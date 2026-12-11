"""Staff login: every page and action locked, first-login setup (new password + two-step code), code replay, lockout,
IP block, roles, CSRF, cookie flags, idle timeout, disabled users, last admin, activity log, service key."""

from contextlib import contextmanager
from datetime import timedelta

import pyotp
import pytest
from fastapi.testclient import TestClient

from app import api, auth, auth_web

GOOD = "Kesar-Mango-42!"


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "on")
    monkeypatch.setenv("REQUIRE_2FA", "all")
    monkeypatch.delenv("SERVICE_TOKEN", raising=False)

    @contextmanager
    def conn():
        yield db
    monkeypatch.setattr(auth_web, "_connect", conn)
    monkeypatch.setattr(api, "connect", conn)
    return TestClient(api.app)


def _secret(db, username):
    return db.execute("SELECT totp_secret FROM users WHERE username = %s", (username,)).fetchone()["totp_secret"]


def make_user(db, c, username, role="staff", password=GOOD):
    """Create a user and finish the first login. Returns the TOTP secret."""
    _, tmp = auth.create_user(db, username, username.title(), role, "test")
    r = c.post("/auth/login", json={"username": username, "password": tmp})
    assert r.status_code == 200 and r.json()["stage"] == "setup"
    info = c.get("/auth/setup").json()
    assert info["need_password"] and info["need_totp"] and "<svg" in info["qr_svg"]
    r = c.post("/auth/setup", json={"new_password": password, "code": pyotp.TOTP(info["secret"]).now()})
    assert r.status_code == 200 and r.json() == {"stage": "ok"}
    return info["secret"]


def test_everything_is_locked_without_login(client):
    c = client
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.get("/login").status_code == 200 and c.get("/health").status_code == 200
    for method, path in [("GET", "/shortages"), ("GET", "/orders/board"), ("POST", "/orders"), ("POST", "/picklist/save"),
                         ("POST", "/purchase/entries"), ("POST", "/imports"), ("GET", "/admin/users"),
                         ("POST", "/sync/now"), ("GET", "/docs"), ("GET", "/openapi.json")]:
        assert c.request(method, path).status_code == 401, path


def test_first_login_setup_then_code(client, db):
    c = client
    secret = make_user(db, c, "ramesh", "admin")
    me = c.get("/auth/me").json()
    assert (me["username"], me["role"], me["stage"]) == ("ramesh", "admin", "ok")
    assert c.get("/shortages").status_code == 200
    u = db.execute("SELECT * FROM users WHERE username = 'ramesh'").fetchone()
    assert u["password_hash"].startswith("$argon2id$") and GOOD not in u["password_hash"]
    assert u["totp_enabled"] and not u["must_change_password"]
    # the session key is stored only as a hash
    token = c.cookies.get(auth.COOKIE)
    assert db.execute("SELECT count(*) AS n FROM sessions WHERE token_hash = %s", (token,)).fetchone()["n"] == 0

    assert c.post("/auth/logout").status_code == 200
    assert c.get("/auth/me").status_code == 401
    r = c.post("/auth/login", json={"username": "RAMESH ", "password": GOOD})   # capitals / spaces don't matter
    assert r.json()["stage"] == "totp"
    assert c.get("/shortages").status_code == 401                               # password alone is not enough
    used = pyotp.TOTP(secret).now()                                              # already used at the setup
    assert c.post("/auth/totp", json={"code": used}).status_code == 401          # a code can't be used twice
    nxt = pyotp.TOTP(secret).at(int(__import__("time").time()) + 30)
    assert c.post("/auth/totp", json={"code": nxt}).status_code == 200
    assert c.get("/shortages").status_code == 200


def test_setup_refuses_weak_password_and_wrong_code(client, db):
    c = client
    _, tmp = auth.create_user(db, "suresh", "", "staff", "test")
    c.post("/auth/login", json={"username": "suresh", "password": tmp})
    secret = c.get("/auth/setup").json()["secret"]
    code = pyotp.TOTP(secret).now()
    assert c.post("/auth/setup", json={"new_password": "short", "code": code}).status_code == 400
    assert c.post("/auth/setup", json={"new_password": "password123", "code": code}).status_code == 400
    assert c.post("/auth/setup", json={"new_password": "suresh-is-me-2026", "code": code}).status_code == 400  # username
    assert c.post("/auth/setup", json={"new_password": tmp, "code": code}).status_code == 400   # the given one
    assert c.post("/auth/setup", json={"new_password": GOOD, "code": "000000"}).status_code == 401
    assert c.get("/auth/setup").json()["secret"] == secret        # the QR stays the same until confirmed
    assert c.post("/auth/setup", json={"new_password": GOOD, "code": code}).status_code == 200


def test_lockout_and_ip_block(client, db, monkeypatch):
    c = client
    make_user(db, c, "mohan")
    c.post("/auth/logout")
    for _ in range(auth.MAX_FAILS):
        assert c.post("/auth/login", json={"username": "mohan", "password": "wrong-one-123"}).status_code == 401
    r = c.post("/auth/login", json={"username": "mohan", "password": GOOD})      # right password, still locked
    assert r.status_code == 423 and "locked on this computer" in r.json()["detail"]
    assert db.execute("SELECT count(*) AS n FROM auth_log WHERE event = 'locked'").fetchone()["n"] == 1
    # ... but only on THAT computer: the owner's own PC still logs in (a stranger can't lock them out)
    monkeypatch.setenv("TRUST_PROXY", "yes")
    own_pc = {"X-Forwarded-For": "10.0.0.7"}
    assert c.post("/auth/login", json={"username": "mohan", "password": GOOD}, headers=own_pc).json()["stage"] == "totp"
    assert "mohan" in auth.locked_usernames(db)                                  # shown as locked to the admin
    auth.unlock_user(db, db.execute("SELECT id FROM users WHERE username='mohan'").fetchone()["id"], "boss")
    assert "mohan" not in auth.locked_usernames(db)
    assert c.post("/auth/login", json={"username": "mohan", "password": GOOD}).json()["stage"] == "totp"
    # wrong tries from many different places: locked everywhere
    for i in range(auth.GLOBAL_MAX_FAILS):
        c.post("/auth/login", json={"username": "mohan", "password": "nope-nope-1"}, headers={"X-Forwarded-For": f"10.1.0.{i}"})
    r = c.post("/auth/login", json={"username": "mohan", "password": GOOD}, headers=own_pc)
    assert r.status_code == 423 and "different places" in r.json()["detail"]
    monkeypatch.delenv("TRUST_PROXY")
    # an unknown user gets the same answer as a wrong password
    assert c.post("/auth/login", json={"username": "nobody", "password": "x"}).json()["detail"] == "Wrong username or password."
    db.execute("""INSERT INTO auth_log (event, username, ip) SELECT 'login_bad', 'x', 'testclient'
                  FROM generate_series(1, %s)""", (auth.IP_MAX_FAILS,))
    db.commit()
    assert c.post("/auth/login", json={"username": "anyone", "password": "x"}).status_code == 429


def test_roles_admin_only_actions(client, db):
    c = client
    make_user(db, c, "staffer")
    assert c.get("/admin/users").status_code == 403
    assert c.post("/orders/1/delete-platform").status_code == 403
    assert c.post("/dashboard/decision", json={"order_number": "X", "skus": ["A"], "close": True}).status_code == 403
    assert c.post("/import").status_code == 403
    c.post("/auth/logout")
    make_user(db, c, "boss", "admin")
    users = c.get("/admin/users").json()["users"]
    assert {u["username"] for u in users} == {"staffer", "boss"} and "password_hash" not in users[0]
    r = c.post("/admin/users", json={"username": "New.Person", "full_name": "New Person", "role": "staff"})
    assert r.status_code == 200 and r.json()["user"]["username"] == "new.person"   # usernames are kept lower case
    assert len(r.json()["temp_password"]) == 12
    assert c.post("/admin/users", json={"username": "new.person"}).status_code == 409
    assert c.post("/admin/users", json={"username": "bad name!"}).status_code == 400
    assert c.post("/admin/users", json={"username": "x", "role": "staff"}).status_code == 400
    assert c.post("/admin/users", json={"username": "someone", "role": "owner"}).status_code == 400
    boss = next(u for u in users if u["username"] == "boss")
    assert c.post(f"/admin/users/{boss['id']}", json={"role": "staff"}).status_code == 400   # not yourself
    assert c.post(f"/admin/users/{boss['id']}/reset-password").status_code == 400            # own account: no
    assert c.post(f"/admin/users/{boss['id']}/reset-2fa").status_code == 400
    assert c.get("/auth/me").status_code == 200                                               # still logged in
    log = c.get("/admin/log", params={"kind": "auth"}).json()["rows"]
    assert any(r["event"] == "user_created" for r in log)


def test_disable_reset_and_idle(client, db):
    admin = client
    make_user(db, admin, "chief", "admin")
    staff = TestClient(api.app)
    make_user(db, staff, "worker")
    assert staff.get("/shortages").status_code == 200
    wid = db.execute("SELECT id FROM users WHERE username = 'worker'").fetchone()["id"]
    assert admin.post(f"/admin/users/{wid}", json={"active": False}).status_code == 200
    assert staff.get("/shortages").status_code == 401                       # thrown out at once
    assert admin.post(f"/admin/users/{wid}", json={"active": True}).status_code == 200
    tmp = admin.post(f"/admin/users/{wid}/reset-password").json()["temp_password"]
    r = staff.post("/auth/login", json={"username": "worker", "password": tmp})
    assert r.json()["stage"] == "setup"                                      # must choose a new password
    # idle too long -> logged out
    db.execute("UPDATE sessions SET last_seen_at = now() - interval '13 hours' WHERE stage = 'ok'")
    db.commit()
    assert admin.get("/shortages").status_code == 401


def test_last_admin_and_reset_2fa(client, db):
    c = client
    make_user(db, c, "only.admin", "admin")
    me = db.execute("SELECT id FROM users WHERE username = 'only.admin'").fetchone()["id"]
    with pytest.raises(auth.AuthError):
        auth.update_user(db, me, {"id": 999, "username": "x"}, role="staff")   # the last admin
    staff_id = auth.create_user(db, "helper", "", "staff", "t")[0]["id"]
    assert c.post(f"/admin/users/{staff_id}/reset-2fa").status_code == 200
    assert db.execute("SELECT totp_enabled FROM users WHERE id = %s", (staff_id,)).fetchone()["totp_enabled"] is False


def test_reset_password_still_needs_the_code(client, db):
    """A password reset keeps Google Authenticator: the one-time password alone must NOT be a full login."""
    admin = client
    make_user(db, admin, "chief2", "admin")
    staff = TestClient(api.app)
    secret = make_user(db, staff, "worker2")
    staff.post("/auth/logout")
    wid = db.execute("SELECT id FROM users WHERE username = 'worker2'").fetchone()["id"]
    tmp = admin.post(f"/admin/users/{wid}/reset-password").json()["temp_password"]
    assert staff.post("/auth/login", json={"username": "worker2", "password": tmp}).json()["stage"] == "setup"
    info = staff.get("/auth/setup").json()
    assert info["need_password"] and info["need_code"] and not info["need_totp"] and "secret" not in info  # no new QR
    new = "Pista-Badam-77#"
    r = staff.post("/auth/setup", json={"new_password": new})                                  # no code
    assert r.status_code == 401 and "Google Authenticator" in r.json()["detail"]
    assert staff.post("/auth/setup", json={"new_password": new, "code": "000000"}).status_code == 401
    assert staff.get("/shortages").status_code == 401                                         # still not logged in
    u = db.execute("SELECT must_change_password FROM users WHERE id = %s", (wid,)).fetchone()
    assert u["must_change_password"] is True                                                  # nothing changed
    code = pyotp.TOTP(secret).at(int(__import__("time").time()) + 30)
    assert staff.post("/auth/setup", json={"new_password": new, "code": code}).json() == {"stage": "ok"}
    assert staff.get("/shortages").status_code == 200
    staff.post("/auth/logout")
    assert staff.post("/auth/login", json={"username": "worker2", "password": new}).json()["stage"] == "totp"


def test_history_filter_finds_the_words_on_screen(client, db):
    c = client
    make_user(db, c, "boss3", "admin")
    other = TestClient(api.app)
    other.post("/auth/login", json={"username": "boss3", "password": "not-it-at-all"})          # "Wrong password"
    rows = c.get("/admin/log", params={"kind": "auth", "q": "wrong"}).json()
    assert rows["labels"]["login_bad"] == "Wrong password"
    assert {r["event"] for r in rows["rows"]} == {"login_bad"}                                  # found by the label
    assert any(r["event"] == "user_created" for r in c.get("/admin/log", params={"q": "role staff"}).json()["rows"]) is False
    assert any(r["event"] == "user_created" for r in c.get("/admin/log", params={"q": "role admin"}).json()["rows"])  # details
    c.post("/admin/users", json={"username": "temp.one", "role": "staff"})                     # an activity row
    act = c.get("/admin/log", params={"kind": "activity", "q": "testclient"}).json()["rows"]   # by IP
    assert any(r["path"] == "/admin/users" for r in act)


def test_change_password_is_locked_after_wrong_tries(client, db):
    c = client
    make_user(db, c, "guess.me")
    for _ in range(auth.MAX_FAILS):
        assert c.post("/auth/password", json={"old_password": "wrong-old-1", "new_password": "Naya-Password-9"}).status_code == 401
    r = c.post("/auth/password", json={"old_password": GOOD, "new_password": "Naya-Password-9"})   # right one: locked now
    assert r.status_code == 423
    assert auth.verify_password(db.execute("SELECT password_hash FROM users WHERE username = 'guess.me'").fetchone()["password_hash"], GOOD)


def test_csrf_cookies_headers_and_activity(client, db, monkeypatch):
    c = client
    make_user(db, c, "clerk")
    evil = c.post("/products/stock", json={"skus": ["AE1"]}, headers={"Origin": "http://evil.example"})
    assert evil.status_code == 403
    ok = c.post("/products/stock", json={"skus": ["AE1"]}, headers={"Origin": "http://testserver"})
    assert ok.status_code == 200
    assert ok.headers["X-Frame-Options"] == "DENY" and ok.headers["X-Content-Type-Options"] == "nosniff"
    assert db.execute("SELECT count(*) AS n FROM activity_log").fetchone()["n"] == 0   # a read: not "who saved what"
    c.post("/purchase/requests", json={}, headers={"Origin": "http://testserver"})       # an action (refused: no items)
    row = db.execute("SELECT username, method, path, status FROM activity_log ORDER BY id DESC LIMIT 1").fetchone()
    assert (row["username"], row["method"], row["path"], row["status"]) == ("clerk", "POST", "/purchase/requests", 422)
    # cookie flags: HttpOnly + SameSite always; Secure behind HTTPS
    c.post("/auth/logout")
    r = c.post("/auth/login", json={"username": "clerk", "password": GOOD})
    sc = r.headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=lax" in sc and "secure" not in sc
    monkeypatch.setenv("TRUST_PROXY", "yes")
    r = c.post("/auth/login", json={"username": "clerk", "password": GOOD}, headers={"X-Forwarded-Proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


def test_auto_refresh_does_not_keep_the_login_alive(client, db):
    c = client
    make_user(db, c, "night.shift")
    db.execute("UPDATE sessions SET last_seen_at = now() - interval '2 hours' WHERE stage = 'ok'")
    db.commit()
    seen = lambda: db.execute("SELECT last_seen_at FROM sessions WHERE stage = 'ok'").fetchone()["last_seen_at"]  # noqa: E731
    before = seen()
    assert c.get("/sync/status", headers={"X-Auto": "1"}).status_code == 200      # auto-refresh: still allowed ...
    assert seen() == before                                                       # ... but not counted as activity
    assert c.get("/sync/status").status_code == 200                               # a person clicked: counted
    assert seen() > before
    db.execute("UPDATE sessions SET last_seen_at = now() - interval '13 hours' WHERE stage = 'ok'")
    db.commit()
    assert c.get("/sync/status", headers={"X-Auto": "1"}).status_code == 401      # left open all night: logged out


def test_role_change_only(client, db):
    c = client
    make_user(db, c, "boss2", "admin")
    sid = auth.create_user(db, "promote.me", "", "staff", "t")[0]["id"]
    r = c.post(f"/admin/users/{sid}", json={"role": "admin"})                     # name / active not sent
    assert r.status_code == 200 and r.json()["user"]["role"] == "admin" and r.json()["user"]["is_active"] is True
    r = c.post(f"/admin/users/{sid}", json={"full_name": "Promoted Person"})
    assert r.json()["user"]["full_name"] == "Promoted Person" and r.json()["user"]["role"] == "admin"
    assert c.post(f"/admin/users/{sid}/unlock").status_code == 200
    assert c.post("/admin/users/99999/unlock").status_code == 404


def test_service_token(client, monkeypatch):
    c = client
    assert c.get("/products/search", params={"q": "AE1"}).status_code == 401
    monkeypatch.setenv("SERVICE_TOKEN", "s3rvice-key-for-supplier-hub")
    assert c.get("/products/search", params={"q": "AE1"}, headers={"X-Service-Token": "wrong"}).status_code == 401
    assert c.get("/products/search", params={"q": "AE1"},
                 headers={"X-Service-Token": "s3rvice-key-for-supplier-hub"}).status_code == 200
    assert c.get("/shortages", headers={"X-Service-Token": "s3rvice-key-for-supplier-hub"}).status_code == 401  # not listed


def test_auth_off_for_tests_only(db, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "off")
    monkeypatch.delenv("READ_ONLY", raising=False)
    assert TestClient(api.app).get("/auth/me").json() == {"auth": False, "read_only": False}
    assert timedelta(hours=auth.get_settings().session_idle_hours) == timedelta(hours=12)


def test_test_copy_refuses_every_save(client, db, monkeypatch):
    """READ_ONLY=yes (the VPS test copy before moving day): log in, look and search; every save is refused."""
    c = client
    make_user(db, c, "tester", "admin")
    assert c.get("/auth/me").json()["read_only"] is False
    monkeypatch.setenv("READ_ONLY", "yes")
    assert c.get("/auth/me").json()["read_only"] is True
    saves = ["/orders", "/orders/edit", "/orders/clients", "/picklist/save", "/purchase/entries", "/purchase/requests",
             "/imports", "/edits/purchase-invoice", "/edits/undo", "/quotations", "/pricelists/save", "/bom/kit",
             "/bom/changes", "/accounts/mark", "/reorder/ordered", "/dashboard/decision", "/aee/learn", "/admin/users",
             "/admin/users/1/reset-password", "/import"]
    for path in saves:
        r = c.post(path, json={})
        assert r.status_code == 423 and "TEST copy" in r.json()["detail"], path
    n_users = db.execute("SELECT count(*) AS n FROM users").fetchone()["n"]
    assert c.post("/admin/users", json={"username": "x", "full_name": "X", "role": "staff"}).status_code == 423
    assert db.execute("SELECT count(*) AS n FROM users").fetchone()["n"] == n_users
    # reading still works
    assert c.get("/shortages").status_code != 423
    assert c.post("/products/search/bulk", json={"lines": [{"query": "AE1"}]}).status_code == 200
    assert {"/sync/now", "/bom/read", "/products/stock", "/invoices/extract"} <= auth_web.TEST_COPY_POSTS
    # refused even without a login (no save can slip through before the login check)
    c.post("/auth/logout")
    assert c.post("/orders", json={}).status_code == 423
    monkeypatch.setenv("READ_ONLY", "no")
    assert c.post("/orders", json={}).status_code == 401
