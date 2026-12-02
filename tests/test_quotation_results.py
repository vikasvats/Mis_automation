"""Quotations step 3: Won (an order punched from it reaches Order_Log, or an order no. is linked), Lost with a reason,
Reopen (admin), follow-up list, win rate."""
import uuid
from datetime import date, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app import quotation as qt
from tests.test_orders import FakeSheet, products  # noqa: F401

STAFF = {"username": "ramesh", "role": "staff"}
OTHER = {"username": "suresh", "role": "staff"}
ADMIN = {"username": "boss", "role": "admin"}
TODAY = date.today()


def quote(db, party="KNOWTEQ EQUIPCARE LLP", stage="sent", total_qty=2):
    b = {"request_id": str(uuid.uuid4()), "party": party, "quote_date": TODAY.isoformat(),
         "lines": [{"sku": "AE11248", "qty": total_qty, "rate": 9000}]}
    q = qt.save(db, b, STAFF)["quotation"]
    if stage in ("pending", "approved", "sent"):
        qt.submit(db, q["id"], STAFF)
    if stage in ("approved", "sent"):
        qt.approve(db, q["id"], ADMIN)
    if stage == "sent":
        qt.mark_sent(db, q["id"], STAFF, "whatsapp", phone="9811012345")
    return qt.get(db, q["id"])


@pytest.fixture
def api(monkeypatch, test_db_url):
    sheet = FakeSheet()
    monkeypatch.setattr("app.api.get_order_sheet", lambda: sheet)
    monkeypatch.setattr("app.api.connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    from app.api import app
    return TestClient(app), sheet


def punch_body(products, quote_id=None, po="PO-77"):  # noqa: F811
    return {"request_id": str(uuid.uuid4()), "customer": "KNOWTEQ EQUIPCARE LLP", "po_number": po,
            "po_date": TODAY.isoformat(), "order_date": TODAY.isoformat(), "enquiry_number": "AEE/Q/26-27/001",
            "quote_id": quote_id,
            "lines": [{"product_id": products["segment"], "received_qty": "2", "quoted_qty": "2", "unit_price": "9000"}]}


def test_punch_from_quotation_wins_it(db, products, api):  # noqa: F811
    client, sheet = api
    q = quote(db)
    r = client.post("/orders", json=punch_body(products, q["id"]))
    assert r.status_code == 200, r.text
    o = r.json()
    assert o["status"] == "sent" and o["quote_no"] == q["quote_no"]
    w = qt.get(db, q["id"])
    assert w["status"] == "won" and w["won_order_no"] == o["order_number"] and [x["order_number"] for x in w["orders"]] == [o["order_number"]]
    # a second PO against the same quotation: written in its history, still won with the first order
    o2 = client.post("/orders", json=punch_body(products, q["id"], po="PO-78")).json()
    w = qt.get(db, q["id"])
    assert w["won_order_no"] == o["order_number"] and [e["action"] for e in w["events"]][-2:] == ["won", "another order"]
    assert o2["order_number"] in w["events"][-1]["detail"]
    # Retry of an already sent order: not written twice
    client.post(f"/orders/{o['id']}/send", json={})
    assert sum(e["action"] in ("won", "another order") for e in qt.get(db, q["id"])["events"]) == 2


def test_punch_from_unapproved_or_lost_quotation_is_refused(db, products, api):  # noqa: F811
    client, sheet = api
    d = quote(db, stage="draft")
    r = client.post("/orders", json=punch_body(products, d["id"]))
    assert r.status_code == 409 and "not approved" in r.text and sheet.calls == 0
    s = quote(db)
    qt.mark_lost(db, s["id"], STAFF, "Price high")
    r = client.post("/orders", json=punch_body(products, s["id"]))
    assert r.status_code == 409 and "Lost" in r.text and sheet.calls == 0


def test_failed_then_retry_wins(db, products, api):  # noqa: F811
    client, sheet = api
    q = quote(db)
    sheet.down = True
    o = client.post("/orders", json=punch_body(products, q["id"])).json()
    assert o["status"] == "failed" and qt.get(db, q["id"])["status"] == "sent"
    sheet.down = False
    o = client.post(f"/orders/{o['id']}/send", json={}).json()
    assert o["status"] == "sent" and qt.get(db, q["id"])["status"] == "won"


def test_lost_and_reopen(db, products):  # noqa: F811
    q = quote(db)
    with pytest.raises(qt.QuoteError, match="Choose why"):
        qt.mark_lost(db, q["id"], STAFF, "bad luck")
    with pytest.raises(qt.QuoteError, match="Write why"):
        qt.mark_lost(db, q["id"], STAFF, "Other")
    with pytest.raises(qt.QuoteError, match="only they or an admin"):
        qt.mark_lost(db, q["id"], OTHER, "Price high")
    lo = qt.mark_lost(db, q["id"], STAFF, "Price high", "they got it at 8000", "8000")["quotation"]
    assert lo["status"] == "lost" and lo["lost_reason"] == "Price high" and lo["lost_rate"] == 8000
    with pytest.raises(qt.QuoteError, match="Only an admin"):
        qt.reopen(db, q["id"], STAFF)
    back = qt.reopen(db, q["id"], ADMIN, "client came back")["quotation"]
    assert back["status"] == "sent" and back["lost_reason"] == "" and back["lost_rate"] is None
    d = quote(db, stage="draft")
    with pytest.raises(qt.QuoteError, match="went to the client"):
        qt.mark_lost(db, d["id"], STAFF, "Price high")


def test_link_an_order_punched_another_way(db, products):  # noqa: F811
    db.execute("""INSERT INTO order_log_lines (sheet_row, order_number, customer, po_number, sku)
                  VALUES (2, 'AEE/ORD/900', 'KNOWTEQ EQUIPCARE LLP', '4500', 'AE11248'),
                         (3, 'AEE/ORD/901', 'SOMEONE ELSE', '4501', 'AE11248')""")
    db.commit()
    q = quote(db, stage="approved")
    with pytest.raises(qt.QuoteError, match="not in Order_Log"):
        qt.link_order(db, q["id"], STAFF, "AEE/ORD/999")
    w = qt.link_order(db, q["id"], STAFF, "aee/ord/900")
    assert w["quotation"]["status"] == "won" and w["quotation"]["won_order_no"] == "AEE/ORD/900" and "warning" not in w
    with pytest.raises(qt.QuoteError, match="already linked"):
        qt.link_order(db, q["id"], STAFF, "AEE/ORD/900")
    q2 = quote(db)
    w = qt.link_order(db, q2["id"], STAFF, "AEE/ORD/901")
    assert "SOMEONE ELSE" in w["warning"]
    qt.reopen(db, q["id"], ADMIN)
    assert qt.get(db, q["id"])["status"] == "approved"            # never sent: back to approved


def test_follow_up_list(db, products):  # noqa: F811
    q = quote(db)
    assert qt.followup_count(db) == 0                             # sent today
    db.execute("UPDATE quotations SET sent_at = now() - interval '4 days' WHERE id = %s", (q["id"],))
    db.commit()
    assert [x["quote_no"] for x in qt.followups(db)["quotations"]] == [q["quote_no"]]
    f = qt.follow_up(db, q["id"], STAFF, "will order next week")["quotation"]
    assert f["followups"] == 1 and f["followup_note"] == "will order next week" and qt.followup_count(db) == 0
    # validity ends within 2 days: listed again even though followed up yesterday
    db.execute("UPDATE quotations SET followup_at = now() - interval '1 day', valid_until = current_date + 1 WHERE id = %s", (q["id"],))
    db.commit()
    assert qt.followup_count(db) == 1
    qt.mark_lost(db, q["id"], STAFF, "No reply from client")
    assert qt.followup_count(db) == 0


def test_stats(db, products):  # noqa: F811
    a, b, c = quote(db), quote(db), quote(db, total_qty=10)
    quote(db, stage="draft")
    db.execute("""INSERT INTO order_log_lines (sheet_row, order_number, customer, po_number, sku)
                  VALUES (2, 'AEE/ORD/900', 'KNOWTEQ EQUIPCARE LLP', '4500', 'AE11248')""")
    db.commit()
    qt.link_order(db, a["id"], STAFF, "AEE/ORD/900")
    qt.mark_lost(db, b["id"], STAFF, "Price high")
    qt.mark_lost(db, c["id"], STAFF, "Delivery time")
    s = qt.stats(db, 90)
    assert s["count"] == {"won": 1, "lost": 2, "draft": 1} and s["win_rate"] == 33
    assert s["win_rate_value"] == round(100 * a["total"] / (a["total"] + b["total"] + c["total"]))
    assert dict(s["lost_reasons"]) == {"Price high": 1, "Delivery time": 1}
    assert s["makers"][0]["maker"] == "ramesh" and s["makers"][0]["total"] == 4
    assert qt.register(db, status="open")["quotations"] == []


def test_won_order_deleted_and_punched_again(db, products, api):  # noqa: F811
    client, sheet = api
    q = quote(db)
    o = client.post("/orders", json=punch_body(products, q["id"])).json()
    assert qt.get(db, q["id"])["won_order_no"] == o["order_number"]
    from app import orders

    def gone(conn):   # Order_Log read again: the order's rows were deleted by hand
        conn.execute("DELETE FROM order_log_lines")
        conn.commit()
    old = orders.mark_removed(db, o["id"], gone)
    assert old["quote_id"] == q["id"]                       # the page carries it into the punch form again
    again = client.post("/orders", json=punch_body(products, q["id"], po="PO-77B")).json()
    w = qt.get(db, q["id"])
    assert w["status"] == "won" and w["won_order_no"] == again["order_number"] != o["order_number"]
    assert "was deleted from Order_Log" in w["events"][-1]["detail"]
