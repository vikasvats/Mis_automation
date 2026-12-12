"""The live picklist links: open without login, read only, no prices, right group, 30 days, follow the changes."""
import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import api, auth_web
from app import dispatch_edit as de
from app import picklist_link as pl
from app import warehouse as wh

TODAY = datetime.now(pl.IST).date()


def add(db, order, items, day=TODAY, status="sent", first_row=10, at=None, **kw):
    db.execute("""INSERT INTO picklists (request_id, status, order_number, customer, po_number, pick_date, items, first_row, rows,
                  transport, manual_transport, city, message, sent_at)
                  VALUES (%s, %s, %s, 'CLIENT <b>', 'PO-9', %s, %s, %s, %s, %s, '', 'Raipur', %s, coalesce(%s, now()))""",
               (uuid.uuid4(), status, order, day, json.dumps(items), first_row, len(items), kw.get("transport", "VRL"),
                kw.get("message", ""), at))
    db.commit()


def wid(db, group):
    return next(w["id"] for w in pl.warehouses(db) if w["wa_group"] == group)


def path(db, group):
    return next(w["path"] for w in pl.links(db) if w["group"] == group)


def item(sku, qty, loc, **kw):
    return {"sku": sku, "qty": str(qty), "location": loc, "unit_price": "777.00", "remark": "", "order_qty": None, **kw}


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "on")

    @contextmanager
    def conn():
        yield db
    monkeypatch.setattr(auth_web, "_connect", conn)
    monkeypatch.setattr(api, "connect", conn)
    return TestClient(api.app)


def test_split_by_location_and_order(db):
    add(db, "AEE/ORD/1", [item("AE1", 4, "122"), item("AE2", 2, "BH-3"), item("AE3", 1, "")], message="Pack well",
        at=datetime.now(pl.IST) - timedelta(minutes=9))
    add(db, "AEE/ORD/2", [item("AE4", 5, "sn 4")], first_row=20)
    o, g = pl.rows(db, wid(db, "office")), pl.rows(db, wid(db, "godown"))
    assert [r["sku"] for r in o] == ["AE1", "AE3"] and [r["sku"] for r in g] == ["AE4", "AE2"]     # the newest on top
    assert o[0]["qty"] == 4 and o[0]["remark"] == "Note: Pack well" and o[1]["remark"] == "" and g[1]["remark"] == "Note: Pack well"
    assert "price" not in json.dumps(o + g) and "777" not in json.dumps(o + g)


def test_location_follows_the_product_list(db):
    db.execute("""INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash)
                  VALUES ('P', 'P', 'AE1', 'Thing', '{"LOCATION": "NG-1", "MAKE": "ITR"}', 'x')""")
    add(db, "AEE/ORD/1", [item("AE1", 4, "122")])
    assert pl.rows(db, wid(db, "office")) == []
    r = pl.rows(db, wid(db, "godown"))[0]
    assert (r["location"], r["make"], r["part"], r["description"]) == ("NG-1", "ITR", "P", "Thing")


def test_only_saved_picklists_of_30_days(db, monkeypatch):
    monkeypatch.setattr(pl, "start_day", lambda conn: TODAY - timedelta(days=400))     # the start day is long ago
    add(db, "AEE/ORD/1", [item("AE1", 1, "")], day=TODAY - timedelta(days=30))
    add(db, "AEE/ORD/2", [item("AE2", 1, "")], day=TODAY - timedelta(days=31))
    add(db, "AEE/ORD/3", [item("AE3", 1, "")], status="failed")
    assert [r["order"] for r in pl.rows(db, wid(db, "office"))] == ["AEE/ORD/1"]


def test_qty_changed_today_is_marked_and_comes_to_the_top(db):
    add(db, "AEE/ORD/1", [item("AE1", 6, "")], day=TODAY, at=datetime.now(pl.IST) - timedelta(minutes=10), first_row=10)
    add(db, "AEE/ORD/2", [item("AE2", 1, "")], first_row=20)
    for q in (8, 10):
        de._picklists_follow_edit(db, {10: {"sku": "AE1", "qty": q, "price": 5}})
    db.commit()
    r = pl.rows(db, wid(db, "office"))[0]
    assert (r["sku"], r["qty"], r["was"], r["state"]) == ("AE1", 10, "6", "changed")
    # only the price: not marked
    de._picklists_follow_edit(db, {20: {"sku": "AE2", "qty": 1, "price": 9}})
    db.commit()
    assert pl.rows(db, wid(db, "office"))[1]["state"] == ""
    # tomorrow it is an ordinary row
    assert pl.rows(db, wid(db, "office"), TODAY + timedelta(days=1))[0]["state"] == ""


def test_added_later_today_is_marked(db):
    add(db, "AEE/ORD/1", [item("AE1", 6, "")], at=datetime.now(pl.IST) - timedelta(minutes=10))
    add(db, "AEE/ORD/1", [item("AE2", 1, "")], first_row=20)
    assert {r["sku"]: r["state"] for r in pl.rows(db, wid(db, "office"))} == {"AE1": "", "AE2": "added"}


def test_opens_without_login_and_nothing_else_does(db, client):
    add(db, "AEE/ORD/1", [item("AE1", 4, "122")])
    url = path(db, "office")
    assert client.get(url).status_code == 200
    r = client.get(url + "/data")
    assert r.status_code == 200 and r.json()["name"] == "All orders" and r.json()["rows"][0]["sku"] == "AE1"
    assert r.headers["cache-control"] == "no-store" and "noindex" in r.headers["x-robots-tag"]
    assert client.get("/live-picklist/" + "0" * 32 + "/data").status_code == 404
    for p in ("/live-picklist/x/data", url + "/../../orders", url + "/data/x", "/picklist/links", "/orders"):
        assert client.get(p).status_code in (401, 404), p
    assert client.post(url + "/data").status_code in (401, 405)
    assert client.post("/admin/warehouses/1/new-link").status_code == 401


def test_new_link_stops_the_old_one(db, client):
    old, other = path(db, "godown"), path(db, "office")
    wh.new_link(db, wid(db, "godown"))
    new = path(db, "godown")
    assert new != old and pl.PUBLIC_PATH.match(new)
    assert client.get(old + "/data").status_code == 404 and client.get(new + "/data").status_code == 200
    assert client.get(other + "/data").json()["name"] == "All orders"


def out(db, row, sku, qty, po="PO-9", party="CLIENT <b>", day=TODAY):
    db.execute("""INSERT INTO stock_moves (source, sheet_row, sku, direction, move_date, date_text, qty, qty_text, ref, party)
                  VALUES ('manual', %s, %s, 'Out', %s, '', %s, %s, %s, %s)""", (row, sku, day, qty, str(qty), po, party))
    db.commit()


def synced(db):
    db.execute("""INSERT INTO sync_status (name, last_ok_at) VALUES ('moves', now())
                  ON CONFLICT (name) DO UPDATE SET last_ok_at = now()""")
    db.commit()


def test_follows_what_the_sheet_has_now(db):
    old = datetime.now(pl.IST) - timedelta(minutes=30)
    add(db, "AEE/ORD/1", [item("AE1", 6, ""), item("AE2", 2, ""), item("AE3", 1, "")], at=old)
    add(db, "AEE/ORD/2", [item("AE1", 6, "")], at=old + timedelta(minutes=5), first_row=20)
    out(db, 10, "AE1", 9)                    # changed by hand 6 -> 9
    out(db, 11, "AE2", 2, po="OTHER")        # the PO typed differently: the client is the same
    out(db, 12, "AE3", 1, po="X", party="SOMEBODY ELSE")
    out(db, 20, "AE1", 6)                    # order 2's row: same SKU, client and PO
    synced(db)
    r = {(x["order"][-1], x["sku"]): (x["qty"], x["was"], x["state"]) for x in pl.rows(db, wid(db, "office"))}
    assert r[("2", "AE1")][0] + r[("1", "AE1")][0] == 15 and r[("1", "AE2")] == (2, "", "")
    assert r[("1", "AE3")] == (1, "", "gone")                # no such Out row of this client any more


def test_saved_after_the_last_read_is_not_removed(db):
    synced(db)
    add(db, "AEE/ORD/1", [item("AE1", 6, "")])
    assert pl.rows(db, wid(db, "office"))[0]["state"] == ""


def test_changed_and_put_back_is_not_marked(db):
    add(db, "AEE/ORD/1", [item("AE1", 6, "")])
    for sku, q in (("AE1", 10), ("AE7", 10), ("AE1", 6)):
        was = db.execute("SELECT items FROM picklists").fetchone()["items"][0]["sku"]
        de._picklists_follow_edit(db, {10: {"sku": sku, "qty": q, "price": 5, "old_sku": was}})
        db.commit()
        r = pl.rows(db, wid(db, "office"))[0]
        assert (r["sku"], r["qty"], r["was"]) == (sku, q, {"AE7": "AE1 × 6"}.get(sku, "6" if q == 10 else ""))
    assert r["state"] == ""


def test_undo_in_edit_history_brings_the_picklist_back(db):
    from app import picklist_merge as pm
    from app import sheet_edit as se
    from tests.test_purchase_edit import STAFF, FakeLP
    add(db, "AEE/ORD/1", [item("AE1", 6, "")])
    out(db, 10, "AE1", 6)
    d = {"request_id": str(uuid.uuid4()), "order_number": "AEE/ORD/1", "items": [{"sku": "AE1", "qty": 4, "row": 2}]}
    pm._top_up(db, FakeLP(), d, [{"row": 2, "inout_row": 10, "old": 6, "new": 10}], STAFF)
    db.commit()
    assert pl.rows(db, wid(db, "office"))[0]["qty"] == 10
    rid = db.execute("SELECT request_id FROM sheet_edits").fetchone()["request_id"]
    se.undo(db, str(rid), STAFF, None, lambda: FakeLP())
    db.commit()
    r = pl.rows(db, wid(db, "office"))[0]
    assert (r["qty"], r["state"]) == (6, "") and db.execute("SELECT qty FROM stock_moves").fetchone()["qty"] == 6
