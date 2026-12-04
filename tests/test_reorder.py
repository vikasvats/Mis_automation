"""Reorder page: what to buy, local and imported apart, from sales, stock, open orders and "Ordered" marks."""
from datetime import date, timedelta

import pytest
from psycopg.types.json import Jsonb

from app import reorder as ro

TODAY = date.today()
ADMIN = {"username": "boss", "role": "admin"}
_row = iter(range(2, 100_000))


def product(db, sku, lead=None, safety=None, moq=None, desc="Thing"):
    extra = {"MAKE": "ITR"}
    if lead:
        extra["Lead Time (From Indent to Receipt)"] = str(lead)
    if safety:
        extra["Safety Factor"] = str(safety)
    if moq:
        extra["MOQ"] = str(moq)
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) VALUES (%s, %s, %s, %s, %s, 'x')",
               ("P-" + sku, "P" + sku, sku, desc, Jsonb(extra)))


def stock(db, sku, qty):
    db.execute("INSERT INTO product_stock (sku, closing_stock) VALUES (%s, %s)", (sku, qty))


def move(db, sku, direction, when, qty, party="CLIENT LTD", ref="PO-1", price=None):
    db.execute("""INSERT INTO stock_moves (source, sheet_row, sku, direction, move_date, date_text, qty, qty_text, party, ref, unit_price)
                  VALUES ('manual', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
               (next(_row), sku, direction, when, when.strftime("%d/%m/%Y"), qty, str(qty), party, ref, price))


@pytest.fixture
def data(db):
    move(db, "AE9", "Out", TODAY - timedelta(days=200), 1)          # the sheet has data from 200 days back
    for sku in ("AE1", "AE2", "AE3", "AE4", "AE5", "AE9"):
        product(db, sku, lead=10 if sku == "AE1" else None)
    product(db, "AE6", desc="Oil Filter")
    for k in range(1, 7):                                           # sold every month
        move(db, "AE1", "Out", TODAY - timedelta(days=30 * k - 5), 30)      # 180 in 180 days: 1 a day
        move(db, "AE2", "Out", TODAY - timedelta(days=30 * k - 5), 18)      # 0.6 a day
        move(db, "AE5", "Out", TODAY - timedelta(days=30 * k - 5), 50, party="STOCK CORRECTION")   # not a sale
    move(db, "AE4", "Out", TODAY - timedelta(days=20), 9)            # sold in one month only
    stock(db, "AE1", 5); stock(db, "AE2", 0); stock(db, "AE3", 2); stock(db, "AE4", 0); stock(db, "AE5", 0)
    # AE2: bought locally once, then imported (the latest purchase): imported, with a local supplier for the gap
    move(db, "AE2", "In", TODAY - timedelta(days=150), 10, party="LOCAL CO", ref="INV-9", price=900)
    db.execute("""INSERT INTO import_history (source, source_row, raw, sku, supplier, invoice_no, invoice_date, received_date,
                  quantity, currency, unit_price, inr_unit) VALUES ('IMPORT IN', 2, '{}', 'AE2', 'FAR LTD', 'F-1', %s, %s, 50, 'USD', 7.5, 700)""",
               (TODAY - timedelta(days=90), TODAY - timedelta(days=80)))
    # AE3: an open customer order needs 5, only 2 in stock
    db.execute("""INSERT INTO order_log_lines (sheet_row, order_number, order_date, customer, po_number, sku, ordered_qty, unit_price)
                  VALUES (2, 'AEE/ORD/1', %s, 'BIG LTD', 'PO-77', 'AE3', 5, 100)""", (TODAY - timedelta(days=3),))
    db.commit()
    return db


def rows(db, **kw):
    return {r["sku"]: r for r in ro.build(db, today=TODAY, **kw)["rows"]}


def test_local_regular_seller(data):
    r = rows(data)["AE1"]
    assert (r["kind"], r["group"], r["daily"], r["lead"], r["level"]) == ("local", "regular", 1.0, 10, 10.0)
    assert (r["up_to"], r["suggested"], r["available"]) == (40.0, 35, 5)        # 10 + 30 days of use - 5 in stock


def test_imported_with_shipping_time_and_local_bridge(data):
    r = rows(data)["AE2"]
    assert (r["kind"], r["group"], r["lead"]) == ("import", "regular", 40)      # 30 days to get ready + 10 shipping
    assert (r["level"], r["up_to"], r["suggested"]) == (24.0, 60.0, 60)          # 0.6 × 40; + 60 days of use
    assert (r["bridge"], r["import_qty"]) == (24, 36)                            # out of stock: buy 24 locally, import 36
    assert r["import"]["supplier"] == "FAR LTD" and r["import"]["ship_days"] == 10
    assert r["local_suppliers"][0]["party"] == "LOCAL CO"
    # a longer get-ready time = a longer lead time
    assert rows(data, prep=60)["AE2"]["lead"] == 70


def test_short_for_orders_and_what_is_left_out(data):
    got = rows(data)
    assert got["AE3"]["group"] == "short" and got["AE3"]["suggested"] == 3      # owed 5, stock 2
    assert "AE4" not in got                      # sold in one month only
    assert "AE5" not in got                      # only stock corrections
    assert "AE6" not in got                      # never sold, nothing owed


def test_ordered_counts_as_on_order_then_closes_when_it_comes(data):
    m = ro.mark_ordered(data, {"sku": "ae1", "qty": 35, "kind": "local", "supplier": "LOCAL CO",
                               "expected_date": (TODAY + timedelta(days=10)).isoformat()}, ADMIN)
    d = ro.build(data, today=TODAY)
    assert "AE1" not in {r["sku"] for r in d["rows"]}                           # 5 + 35 on order: above the level
    (o,) = d["on_order"]
    assert (o["sku"], o["qty"], o["left"], o["late_days"], o["ordered_by"]) == ("AE1", 35, 35, 0, "boss")
    move(data, "AE1", "In", date.today(), 20, party="LOCAL CO", ref="INV-1")     # part came
    data.commit()
    assert ro.close_arrived(data) == 0 and ro.build(data, today=TODAY)["on_order"][0]["left"] == 15
    move(data, "AE1", "In", date.today(), 15, party="STOCK CORRECTION")          # not from a supplier: not counted
    data.commit()
    assert ro.close_arrived(data) == 0
    move(data, "AE1", "In", date.today(), 15, party="LOCAL CO", ref="INV-2")
    data.commit()
    assert ro.close_arrived(data) == 1
    st = data.execute("SELECT status, closed_how FROM reorder_orders WHERE id = %s", (m["id"],)).fetchone()
    assert (st["status"], st["closed_how"]) == ("received", "came In")
    with pytest.raises(ro.ReorderError):
        ro.set_status(data, m["id"], "cancelled", ADMIN)                         # not open any more


def test_moq_and_on_order_of_an_item_not_listed(data):
    data.execute("""UPDATE products SET extra = extra || '{"MOQ": "50"}' WHERE sku = 'AE1'""")
    data.commit()
    assert rows(data)["AE1"]["suggested"] == 50                                  # 35 rounded up to the MOQ
    # an item that is not on the list (never sold, nothing owed) still shows its name on "On order"
    ro.mark_ordered(data, {"sku": "AE6", "qty": 4, "kind": "import", "supplier": "FAR LTD"}, ADMIN)
    (o,) = ro.build(data, today=TODAY)["on_order"]
    assert (o["sku"], o["description"], o["part_number"], o["kind"]) == ("AE6", "Oil Filter", "P-AE6", "import")
    # all of it came: off "On order" at once (closed at the next In/Out read)
    move(data, "AE6", "In", date.today(), 4, party="FAR LTD", ref="F-2")
    data.commit()
    assert ro.build(data, today=TODAY)["on_order"] == [] and ro.build(data, today=TODAY)["summary"]["on_order"] == 0


def test_api(data, monkeypatch):
    from contextlib import contextmanager

    from fastapi.testclient import TestClient

    from app import api, auth_web

    @contextmanager
    def conn():
        yield data
    monkeypatch.setattr(api, "connect", conn)
    monkeypatch.setattr(auth_web, "_connect", conn)
    c = TestClient(api.app)
    r = c.get("/reorder")
    assert r.status_code == 200 and {x["sku"] for x in r.json()["rows"]} >= {"AE1", "AE2", "AE3"}
    assert c.get("/reorder", params={"days": 5}).status_code == 422
    assert c.post("/reorder/ordered", json={"sku": "AE1", "qty": 0, "kind": "local"}).status_code == 422
    r = c.post("/reorder/ordered", json={"sku": "AE1", "qty": 35, "kind": "local", "supplier": "LOCAL CO",
                                         "expected_date": TODAY.isoformat()})
    assert r.status_code == 200
    mid = r.json()["id"]
    assert c.get("/reorder").json()["summary"]["on_order"] == 1
    assert c.post(f"/reorder/ordered/{mid}/lost").status_code == 422
    assert c.post(f"/reorder/ordered/{mid}/received").status_code == 200
    assert c.post(f"/reorder/ordered/{mid}/cancelled").status_code == 409            # already closed


def test_dashboard_shows_on_order(data):
    from app import dashboard
    low = lambda: {r["sku"]: r for r in dashboard.running_low(data, days=180, today=TODAY)}  # noqa: E731
    assert low()["AE1"]["on_order"] is None
    ro.mark_ordered(data, {"sku": "AE1", "qty": 20, "kind": "local", "supplier": "LOCAL CO",
                           "expected_date": (TODAY - timedelta(days=2)).isoformat()}, ADMIN)
    ro.mark_ordered(data, {"sku": "AE1", "qty": 5, "kind": "local", "expected_date": (TODAY + timedelta(days=5)).isoformat()}, ADMIN)
    oo = low()["AE1"]["on_order"]
    assert (oo["qty"], oo["expected"], oo["late_days"], oo["suppliers"]) == (
        25, (TODAY - timedelta(days=2)).isoformat(), 2, ["LOCAL CO"])


def test_checks(data):
    with pytest.raises(ro.ReorderError, match="ITEM LIST"):
        ro.mark_ordered(data, {"sku": "ZZ1", "qty": 1, "kind": "local"}, ADMIN)
    with pytest.raises(ro.ReorderError, match="more than 0"):
        ro.mark_ordered(data, {"sku": "AE1", "qty": 0, "kind": "local"}, ADMIN)
    with pytest.raises(ro.ReorderError, match="local purchase or an import"):
        ro.mark_ordered(data, {"sku": "AE1", "qty": 1, "kind": "air"}, ADMIN)
    with pytest.raises(ro.ReorderError, match="between"):
        ro.build(data, today=TODAY, days=5)
    m = ro.mark_ordered(data, {"sku": "AE1", "qty": 2, "kind": "local"}, ADMIN)
    assert ro.set_status(data, m["id"], "cancelled", ADMIN) == {"ok": True}
    assert ro.build(data, today=TODAY)["on_order"] == []
