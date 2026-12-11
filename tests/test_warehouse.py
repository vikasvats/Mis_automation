"""Warehouses: the role, who sees what, marking as picked (a qty changed after it, undo), an admin's settings."""
import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import api, auth, auth_web
from app import dispatch_edit as de
from app import picklist_link as pl
from app import warehouse as wh
from app.auth import AuthError
from tests.test_picklist_link import TODAY, add, item, out, path, synced, wid

ADMIN = {"id": 0, "username": "boss", "full_name": "Boss", "role": "admin"}


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "on")
    monkeypatch.setenv("REQUIRE_2FA", "all")

    @contextmanager
    def conn():
        yield db
    monkeypatch.setattr(auth_web, "_connect", conn)
    monkeypatch.setattr(api, "connect", conn)
    return TestClient(api.app)


def staff(db, name="suresh", group="godown"):
    u, pw = auth.create_user(db, name, name.title(), "warehouse", "test")
    wh.assign(db, u["id"], [wid(db, group)])
    return {"id": u["id"], "username": name, "full_name": name.title(), "role": "warehouse", "pw": pw}


def login(db, c, user, pw):
    r = c.post("/auth/login", json={"username": user, "password": pw})
    assert r.status_code == 200, r.text
    if r.json()["stage"] == "setup":
        r = c.post("/auth/setup", json={"new_password": "Kesar-Mango-42!", "code": None})
        assert r.status_code == 200, r.text
    assert r.json()["stage"] == "ok"


def rows(db, user):
    return {r["sku"]: r for r in wh.dashboard(db, user)["rows"]}


def godown(db):
    """One picklist with two godown items and one office item."""
    add(db, "AEE/ORD/1", [item("AE1", 6, "BH-1"), item("AE2", 2, "SN-1"), item("AE3", 1, "122")])
    return db.execute("SELECT id FROM picklists ORDER BY id DESC LIMIT 1").fetchone()["id"]


def test_sees_only_the_own_warehouse_and_no_prices(db):
    godown(db)
    u = staff(db)
    d = wh.dashboard(db, u)
    assert [r["sku"] for r in d["rows"]] == ["AE1", "AE2"] and [w["name"] for w in d["warehouses"]] == ["Godown Bhalaswa"]
    assert "777" not in json.dumps(d) and "price" not in json.dumps(d)
    assert {r["sku"] for r in wh.dashboard(db, ADMIN)["rows"]} == {"AE1", "AE2", "AE3"}
    wh.assign(db, u["id"], [])
    assert wh.dashboard(db, u)["rows"] == []


def test_picked_then_the_qty_changes(db):
    pid, u = godown(db), staff(db)
    g = wid(db, "godown")
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": 6}])
    assert (rows(db, u)["AE1"]["left"], rows(db, u)["AE2"]["left"]) == (0, 2)
    # again (the answer was lost, two phones): refused, never counted twice
    with pytest.raises(AuthError):
        wh.mark(db, u, pid, g, [{"sku": "AE1", "left": 6}])
    de._picklists_follow_edit(db, {10: {"sku": "AE1", "qty": 10, "price": 5}})
    db.commit()
    r = rows(db, u)["AE1"]
    assert (r["qty"], r["picked"], r["left"]) == (10, 6, 4)
    # the page still showed 6: nothing is saved
    with pytest.raises(AuthError) as x:
        wh.mark(db, u, pid, g, [{"sku": "AE2", "left": 2}, {"sku": "AE1", "left": 6}])
    assert x.value.status_code == 409 and rows(db, u)["AE2"]["left"] == 2
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": 4}])
    assert rows(db, u)["AE1"]["left"] == 0
    # lowered after picking: put back
    de._picklists_follow_edit(db, {10: {"sku": "AE1", "qty": 3, "price": 5}})
    db.commit()
    assert rows(db, u)["AE1"]["left"] == -7
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": -7}])
    r = rows(db, u)["AE1"]
    assert (r["picked"], r["left"]) == (3, 0)
    # nothing of this is in the stock
    assert db.execute("SELECT count(*) AS n FROM stock_moves").fetchone()["n"] == 0


def test_removed_after_picking_is_put_back(db):
    pid, u = godown(db), staff(db)
    g = wid(db, "godown")
    db.execute("UPDATE picklists SET sent_at = now() - interval '1 hour'")
    out(db, 10, "AE1", 6)
    out(db, 11, "AE2", 2)
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": 6}, {"sku": "AE2", "left": 2}])
    db.execute("DELETE FROM stock_moves WHERE sku = 'AE1'")       # deleted by hand in the sheet
    synced(db)
    r = rows(db, u)["AE1"]
    assert (r["state"], r["left"]) == ("gone", -6)
    db.execute("DELETE FROM picklists")                            # the whole order deleted in the platform
    db.commit()
    for sku in ("AE1", "AE2"):
        db.execute("""INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash)
                      VALUES ('P', 'P', %s, 'Thing', '{"LOCATION": "BH-1"}', 'x')""", (sku,))
    db.commit()
    now = rows(db, u)
    assert {k: (r["order"], r["left"]) for k, r in now.items()} == {"AE1": ("AEE/ORD/1", -6), "AE2": ("AEE/ORD/1", -2)}
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": -6}, {"sku": "AE2", "left": -2}])
    assert rows(db, u) == {}


def test_sku_changed_after_picking(db):
    pid, u = godown(db), staff(db)
    g = wid(db, "godown")
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": 6}])
    de._picklists_follow_edit(db, {10: {"sku": "AE9", "qty": 6, "price": 5, "old_sku": "AE1"}})
    db.execute("""INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash)
                  VALUES ('P', 'P', 'AE1', 'Thing', '{"LOCATION": "BH-1"}', 'x')""")
    db.commit()
    r = rows(db, u)
    assert (r["AE9"]["left"], r["AE1"]["left"]) == (6, -6)


def test_same_sku_twice_on_a_picklist(db):
    add(db, "AEE/ORD/1", [item("AE1", 6, "BH"), item("AE1", 4, "BH")])
    pid, u = db.execute("SELECT id FROM picklists").fetchone()["id"], staff(db)
    d = wh.dashboard(db, u)["rows"]
    assert len(d) == 1 and (d[0]["qty"], d[0]["left"]) == (10, 10)
    wh.mark(db, u, pid, wid(db, "godown"), [{"sku": "AE1", "left": 10}])
    assert wh.dashboard(db, u)["rows"][0]["left"] == 0


def test_undo(db):
    pid, u, other = godown(db), staff(db), staff(db, "anil")
    g = wid(db, "godown")
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": 6}])
    with pytest.raises(AuthError):
        wh.undo(db, other, pid, g)                     # not the one who marked it
    assert rows(db, u)["AE1"]["undo"] and not rows(db, other)["AE1"]["undo"]
    wh.undo(db, u, pid, g)
    assert rows(db, u)["AE1"]["left"] == 6
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": 6}])
    db.execute("UPDATE warehouse_picks SET at = at - interval '1 day'")
    db.commit()
    with pytest.raises(AuthError):
        wh.undo(db, u, pid, g)                         # another day: the admin only
    wh.undo(db, ADMIN, pid, g)
    assert rows(db, u)["AE1"]["left"] == 6


def test_undo_takes_back_only_the_newest_press(db):
    pid, u, other = godown(db), staff(db), staff(db, "anil")
    g = wid(db, "godown")

    def qty(n):
        db.execute("UPDATE picklists SET items = jsonb_set(items, '{0,qty}', %s::jsonb) WHERE id = %s", (f'"{n}"', pid))
        db.commit()
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": 6}])
    qty(10)
    wh.mark(db, u, pid, g, [{"sku": "AE1", "left": 4}])
    wh.undo(db, u, pid, g)
    assert (rows(db, u)["AE1"]["picked"], rows(db, u)["AE1"]["left"]) == (6, 4)      # the first 6 stay picked
    qty(5)
    wh.mark(db, other, pid, g, [{"sku": "AE1", "left": -1}])         # someone else put 1 back
    assert not rows(db, u)["AE1"]["undo"]
    with pytest.raises(AuthError):
        wh.undo(db, u, pid, g)                                       # else the picked qty would be -1
    wh.undo(db, other, pid, g)
    wh.undo(db, u, pid, g)
    assert (rows(db, u)["AE1"]["picked"], rows(db, u)["AE1"]["left"]) == (0, 5)


def test_another_warehouse_is_refused(db):
    pid, u = godown(db), staff(db)
    with pytest.raises(AuthError) as x:
        wh.mark(db, u, pid, wid(db, "office"), [{"sku": "AE3", "left": 1}])
    assert x.value.status_code == 403
    with pytest.raises(AuthError):
        wh.mark(db, u, pid, wid(db, "godown"), [{"sku": "AE3", "left": 1}])
    assert db.execute("SELECT count(*) AS n FROM warehouse_picks").fetchone()["n"] == 0


def test_old_picklists_are_not_asked_for(db):
    start = min(w["created_at"] for w in pl.warehouses(db)).astimezone(pl.IST).date()
    add(db, "AEE/ORD/9", [item("AE1", 6, "BH-1")], day=start - timedelta(days=1), at=datetime.now(pl.IST) - timedelta(days=1))
    assert wh.dashboard(db, ADMIN)["rows"] == []
    if TODAY - start < timedelta(days=29):
        r = pl.rows(db, wid(db, "godown"))[0]
        assert r["left"] == 0 and not r["tracked"]


def test_admin_makes_a_warehouse(db):
    add(db, "AEE/ORD/1", [item("AE1", 6, "RP-1"), item("AE2", 2, "BHX-1"), item("AE3", 2, "BH-1")])
    wh.add(db, " Godown  Raipur ", "rp, bhx", "boss")
    new = next(w for w in wh.listing(db) if w["name"] == "Godown Raipur")
    assert new["codes"] == ["BHX", "RP"] and [r["sku"] for r in pl.rows(db, new["id"])] == ["AE1", "AE2"]   # the longest code wins
    for name, codes in (("Godown raipur", "ZZ"), ("Other", "BH"), ("Other", ""), ("Other", "X"), ("", "ZZ")):
        with pytest.raises(AuthError):
            wh.add(db, name, codes, "boss")
        db.rollback()
    wh.change(db, new["id"], active=False)                # closed: its items are Office's, its link stops
    assert "AE1" in [r["sku"] for r in pl.rows(db, wid(db, "office"))]
    assert pl.warehouse_of(db, new["path"].split("/")[-1]) is None
    with pytest.raises(AuthError):
        wh.change(db, wid(db, "office"), active=False)
    db.rollback()
    wh.add(db, "Third", "RP", "boss")
    with pytest.raises(AuthError):                        # its code is another's by now
        wh.change(db, new["id"], active=True)


def test_login_without_a_phone_code_sees_only_the_warehouse_page(db, client):
    pid, u = godown(db), staff(db)
    r = client.get("/warehouse", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.get("/warehouse/data").status_code == 401
    login(db, client, "suresh", u["pw"])
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/warehouse"
    assert client.get("/warehouse").status_code == 200
    assert [x["sku"] for x in client.get("/warehouse/data").json()["rows"]] == ["AE1", "AE2"]
    for p in ("/orders", "/picklist/links", "/admin/users", "/accounts/list", "/dispatch/history", "/sync/status", "/warehousex",
              "/docs", "/openapi.json", "/picklist?order=AEE/ORD/1"):
        assert client.get(p).status_code in (403, 404), p
    for p in ("/picklist/save", "/admin/warehouses", "/orders/edit", "/sync/now"):
        assert client.post(p, json={}).status_code == 403, p
    g = wid(db, "godown")
    r = client.post("/warehouse/picked", json={"pick": pid, "warehouse": g, "items": [{"sku": "AE1", "left": 6}]})
    assert r.status_code == 200 and next(x for x in r.json()["rows"] if x["sku"] == "AE1")["by"] == "suresh"
    assert client.post("/warehouse/picked", json={"pick": pid, "warehouse": wid(db, "office"), "items": [{"sku": "AE3", "left": 1}]}).status_code == 403
    assert client.post("/warehouse/undo", json={"pick": pid, "warehouse": g}).status_code == 200
    # the public link never says who
    assert "suresh" not in client.get(path(db, "godown") + "/data").text


def test_staff_and_accounts_do_not_get_the_warehouse_page(db, client, monkeypatch):
    monkeypatch.setenv("REQUIRE_2FA", "none")
    for role in ("staff", "accounts"):
        _, pw = auth.create_user(db, "u-" + role, "", role, "test")
        login(db, client, "u-" + role, pw)
        assert client.get("/warehouse/data").status_code == 403
        assert client.get("/warehouse", follow_redirects=False).status_code in (303, 403)
        client.post("/auth/logout")


def test_admin_screens(db, client, monkeypatch):
    monkeypatch.setenv("REQUIRE_2FA", "none")
    _, pw = auth.create_user(db, "boss", "", "admin", "test")
    login(db, client, "boss", pw)
    r = client.post("/admin/users", json={"username": "mahesh", "role": "warehouse"})
    assert r.status_code == 400 and db.execute("SELECT count(*) AS n FROM users").fetchone()["n"] == 1
    g = wid(db, "godown")
    r = client.post("/admin/users", json={"username": "mahesh", "full_name": "Mahesh", "role": "warehouse", "warehouses": [g]})
    uid = r.json()["user"]["id"]
    d = client.get("/admin/users").json()
    assert next(u for u in d["users"] if u["id"] == uid)["warehouses"] == [g]
    assert next(w for w in d["warehouses"] if w["id"] == g)["staff"] == ["Mahesh"]
    assert client.post(f"/admin/users/{uid}/warehouses", json={"warehouses": [g, wid(db, "office")]}).status_code == 200
    assert client.post(f"/admin/users/{uid}/warehouses", json={"warehouses": [99999]}).status_code == 404
    r = client.post("/admin/warehouses", json={"name": "Godown Raipur", "codes": "RP"})
    assert r.status_code == 200 and "Godown Raipur" in [w["name"] for w in r.json()["warehouses"]]
    assert client.post(f"/admin/warehouses/{g}", json={"codes": "BH, SN"}).status_code == 200
    assert client.post(f"/admin/warehouses/{g}", json={"codes": "BH, SN, NG"}).status_code == 200
    # a warehouse user made staff again needs the phone code like everybody (REQUIRE_2FA=all)
    monkeypatch.setenv("REQUIRE_2FA", "all")
    assert auth.needs_2fa("staff") and not auth.needs_2fa("warehouse")


def test_the_office_sees_what_was_picked(db):
    pid, u = godown(db), staff(db)
    wh.mark(db, u, pid, wid(db, "godown"), [{"sku": "AE1", "left": 6}])
    assert wh.pick_status(db, [pid]) == {pid: {"items": 3, "done": 1, "by": "suresh"}}
    assert uuid.UUID(str(db.execute("SELECT request_id FROM picklists").fetchone()["request_id"]))
