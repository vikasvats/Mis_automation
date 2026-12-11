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

TODAY = datetime.now(pl.IST).date()


def add(db, order, items, day=TODAY, status="sent", first_row=10, at=None, **kw):
    db.execute("""INSERT INTO picklists (request_id, status, order_number, customer, po_number, pick_date, items, first_row, rows,
                  transport, manual_transport, city, message, sent_at)
                  VALUES (%s, %s, %s, 'CLIENT <b>', 'PO-9', %s, %s, %s, %s, %s, '', 'Raipur', %s, coalesce(%s, now()))""",
               (uuid.uuid4(), status, order, day, json.dumps(items), first_row, len(items), kw.get("transport", "VRL"),
                kw.get("message", ""), at))
    db.commit()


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
    o, g = pl.rows(db, "office"), pl.rows(db, "godown")
    assert [r["sku"] for r in o] == ["AE1", "AE3"] and [r["sku"] for r in g] == ["AE4", "AE2"]     # the newest on top
    assert o[0]["qty"] == 4 and o[0]["remark"] == "Note: Pack well" and o[1]["remark"] == "" and g[1]["remark"] == "Note: Pack well"
    assert "price" not in json.dumps(o + g) and "777" not in json.dumps(o + g)


def test_location_follows_the_product_list(db):
    db.execute("""INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash)
                  VALUES ('P', 'P', 'AE1', 'Thing', '{"LOCATION": "NG-1", "MAKE": "ITR"}', 'x')""")
    add(db, "AEE/ORD/1", [item("AE1", 4, "122")])
    assert pl.rows(db, "office") == []
    r = pl.rows(db, "godown")[0]
    assert (r["location"], r["make"], r["part"], r["description"]) == ("NG-1", "ITR", "P", "Thing")


def test_only_saved_picklists_of_30_days(db):
    add(db, "AEE/ORD/1", [item("AE1", 1, "")], day=TODAY - timedelta(days=30))
    add(db, "AEE/ORD/2", [item("AE2", 1, "")], day=TODAY - timedelta(days=31))
    add(db, "AEE/ORD/3", [item("AE3", 1, "")], status="failed")
    assert [r["order"] for r in pl.rows(db, "office")] == ["AEE/ORD/1"]


def test_qty_changed_today_is_marked_and_comes_to_the_top(db):
    add(db, "AEE/ORD/1", [item("AE1", 6, "")], day=TODAY, at=datetime.now(pl.IST) - timedelta(minutes=10), first_row=10)
    add(db, "AEE/ORD/2", [item("AE2", 1, "")], first_row=20)
    for q in (8, 10):
        de._picklists_follow_edit(db, {10: {"sku": "AE1", "qty": q, "price": 5}})
    db.commit()
    r = pl.rows(db, "office")[0]
    assert (r["sku"], r["qty"], r["was"], r["state"]) == ("AE1", 10, "6", "changed")
    # only the price: not marked
    de._picklists_follow_edit(db, {20: {"sku": "AE2", "qty": 1, "price": 9}})
    db.commit()
    assert pl.rows(db, "office")[1]["state"] == ""
    # tomorrow it is an ordinary row
    assert pl.rows(db, "office", TODAY + timedelta(days=1))[0]["state"] == ""


def test_added_later_today_is_marked(db):
    add(db, "AEE/ORD/1", [item("AE1", 6, "")], at=datetime.now(pl.IST) - timedelta(minutes=10))
    add(db, "AEE/ORD/1", [item("AE2", 1, "")], first_row=20)
    assert {r["sku"]: r["state"] for r in pl.rows(db, "office")} == {"AE1": "", "AE2": "added"}


def test_opens_without_login_and_nothing_else_does(db, client):
    add(db, "AEE/ORD/1", [item("AE1", 4, "122")])
    url = pl.links(db)["office"]
    assert client.get(url).status_code == 200
    r = client.get(url + "/data")
    assert r.status_code == 200 and r.json()["kind"] == "office" and r.json()["rows"][0]["sku"] == "AE1"
    assert r.headers["cache-control"] == "no-store" and "noindex" in r.headers["x-robots-tag"]
    assert client.get("/live-picklist/" + "0" * 32 + "/data").status_code == 404
    for path in ("/live-picklist/x/data", url + "/../../orders", url + "/data/x", "/picklist/links", "/orders"):
        assert client.get(path).status_code in (401, 404), path
    assert client.post(url + "/data").status_code in (401, 405)
    assert client.post("/picklist/links/office/renew").status_code == 401


def test_new_link_stops_the_old_one(db, client):
    old, other = pl.links(db)["godown"], pl.links(db)["office"]
    new = pl.renew(db, "godown", "ramesh")
    assert new != old and pl.PUBLIC_PATH.match(new)
    assert client.get(old + "/data").status_code == 404 and client.get(new + "/data").status_code == 200
    assert client.get(other + "/data").json()["kind"] == "office"
