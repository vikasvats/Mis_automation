"""Punch Order: checks, local save, sending, safe retry. Uses a fake sheet: Google is never called."""

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg.types.json import Json

from app import orders
from app.order_sheet import OrderSheet, OrderSheetError, OrderSheetNotConfigured, get_order_sheet
from app.orders import OrderError

TODAY = date.today()
CLIENTS = ["G R Infraprojects Ltd", "KNOWTEQ EQUIPCARE LLP"]


class FakeSheet:
    """Behaves like the Apps Script: numbers orders, remembers request ids, checks the PO."""

    def __init__(self):
        self.rows = []          # Order_Log rows added: (order_number, po_number, sku)
        self.seen = {}
        self.calls = 0
        self.next = 656
        self.down = False       # Google unreachable: nothing written
        self.lose_answer = False  # rows written, but the answer never arrives
        self.client_list = list(CLIENTS)
        self.added_clients = []

    def clients(self):
        if self.down:
            raise OrderSheetError("Could not reach the Order sheet: timeout")
        return list(self.client_list)

    def add_client(self, name):
        if self.down:
            raise OrderSheetError("Could not reach the Order sheet: timeout")
        self.added_clients.append(name)
        self.client_list.append(name)
        return {"status": "ok", "name": name, "added": True}

    def punch(self, request_id, order, confirm):
        self.calls += 1
        self.last_order = order
        if self.down:
            raise OrderSheetError("Could not reach the Order sheet: timeout")
        if request_id in self.seen:
            return self.seen[request_id]
        if not confirm:
            numbers = sorted({n for n, po, _ in self.rows if po == order["po_number"]})
            if numbers:
                return {"status": "duplicate_po", "order_numbers": numbers}
        number = f"AEE/ORD/{self.next}"
        self.next += 1
        first = len(self.rows) + 2
        self.rows += [(number, order["po_number"], it["sku"]) for it in order["items"]]
        result = {"status": "ok", "order_number": number, "rows": len(order["items"]), "first_row": first}
        self.seen[request_id] = result
        if self.lose_answer:
            self.lose_answer = False
            raise OrderSheetError("Could not reach the Order sheet: read timed out")
        return result


@pytest.fixture(autouse=True)
def _fresh_cache():
    orders.clear_client_cache()
    yield
    orders.clear_client_cache()


@pytest.fixture
def products(db):
    def add(part, sku, desc, make=None, active=True):
        extra = {"MAKE": make} if make else {}
        return db.execute(
            """INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash, is_active)
               VALUES (%s, %s, %s, %s, %s, 'x', %s) RETURNING id""",
            (part, part.upper().replace(".", ""), sku, desc, Json(extra), active)).fetchone()["id"]
    ids = {
        "segment": add("Case1650.Segment", "AE11248", "Segment ( 1Set-5 Nos)", "D-TRAK"),
        "bolt": add("M18X65 MM", "AE11538", "Hex Bolt", "UNB"),
        "nosku": add("NO.SKU.PART", None, "Thing without SKU"),
        "old": add("OLD.PART", "AE00001", "Inactive part", active=False),
    }
    db.commit()
    return ids


def order(products, **over):
    data = {
        "request_id": uuid.uuid4(),
        "customer": "g r infraprojects ltd",   # case doesn't matter; saved as written in the list
        "po_number": "3400233539",
        "po_date": TODAY - timedelta(days=5),
        "order_date": TODAY,
        "enquiry_number": "AEE/ENQ/NA",
        "lines": [
            {"product_id": products["segment"], "quoted_qty": None, "received_qty": Decimal("5"), "unit_price": Decimal("8700")},
            {"product_id": products["bolt"], "quoted_qty": Decimal("25"), "received_qty": Decimal("20"), "unit_price": Decimal("80.50")},
        ],
    }
    data.update(over)
    return data


def test_punch_saves_then_sends(db, products):
    sheet = FakeSheet()
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)
    assert o["status"] == "sent" and o["order_number"] == "AEE/ORD/656" and o["sheet_first_row"] == 2
    assert o["customer"] == "G R Infraprojects Ltd"
    assert o["total"] == Decimal("45110.00")  # 5*8700 + 20*80.50
    seg = o["lines"][0]
    assert (seg["sku"], seg["part_number"], seg["description"], seg["make"]) == \
        ("AE11248", "Case1650.Segment", "Segment ( 1Set-5 Nos)", "D-TRAK")
    assert seg["quoted_qty"] == seg["received_qty"] == 5   # quoted defaults to received
    sent = sheet.last_order
    assert sent["order_date"] == TODAY.isoformat() and sent["po_date"] == (TODAY - timedelta(days=5)).isoformat()
    assert sent["items"][0] == {"description": "Segment ( 1Set-5 Nos)", "sku": "AE11248", "part_no": "Case1650.Segment",
                                "make": "D-TRAK", "quoted_qty": 5, "received_qty": 5, "unit_price": 8700}
    assert sent["items"][1]["unit_price"] == 80.5 and sent["items"][1]["quoted_qty"] == 25
    json.dumps(sent)  # what goes to Google must be plain JSON


def test_test_orders_are_kept_but_not_listed(db, products):
    sheet = FakeSheet()
    demo = orders.create_and_send(db, sheet, order(products, po_number="DEMO/0000"), CLIENTS)
    real = orders.create_and_send(db, sheet, order(products, po_number="REAL-1"), CLIENTS)
    db.execute("UPDATE orders SET is_test = true, test_note = 'demo' WHERE id = %s", (demo["id"],))
    db.commit()
    assert [o["id"] for o in orders.recent(db)] == [real["id"]]
    assert orders.get_order(db, demo["id"])["is_test"] is True      # still kept, can be opened


ADMIN = {"username": "boss", "role": "admin"}


def _log(rows):
    """A fake Order_Log read: rows = [(sheet_row, order_number, customer, po)]."""
    reads = []

    def read(conn):
        reads.append(1)
        conn.execute("DELETE FROM order_log_lines")
        for row, num, cust, po in rows:
            conn.execute("INSERT INTO order_log_lines (sheet_row, order_number, customer, po_number, sku) "
                         "VALUES (%s, %s, %s, %s, 'AE11248')", (row, num, cust, po))
        conn.commit()
    read.reads = reads
    return read


def test_delete_from_platform_only_after_the_order_is_gone_from_order_log(db, products):
    """The user deleted a wrong order from Order_Log by hand: Delete from platform reads Order_Log again first and
    deletes the platform's record only when the order is really gone (a copy is kept). The sheets are not touched."""
    sheet = FakeSheet()
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)
    po, cust = o["po_number"], "G R Infraprojects Ltd"
    with pytest.raises(OrderError, match=r"still in Order_Log \(AEE/ORD/656: row 3899–3900\)") as e:
        orders.delete_from_platform(db, o["id"], _log([(3899, "AEE/ORD/656", cust, po), (3900, "AEE/ORD/656", cust, po)]), ADMIN)
    assert e.value.code == "still_in_sheet" and orders.get_order(db, o["id"])["status"] == "sent"
    # renumbered in the sheet by hand, same client + PO: still the same order
    with pytest.raises(OrderError, match="AEE/ORD/700"):
        orders.delete_from_platform(db, o["id"], _log([(3899, "AEE/ORD/700", "G R INFRAPROJECTS LTD ", po)]), ADMIN)
    read = _log([(3899, "AEE/ORD/657", "Other Client", "X-1")])
    gone = orders.delete_from_platform(db, o["id"], read, ADMIN, "wrong client")
    assert gone["deleted"] and len(read.reads) == 1
    with pytest.raises(OrderError, match="not found"):
        orders.get_order(db, o["id"])
    assert db.execute("SELECT count(*) AS n FROM order_lines WHERE order_id = %s", (o["id"],)).fetchone()["n"] == 0
    copy = db.execute("SELECT * FROM deleted_rows WHERE what = 'orders' AND ref = %s", (o["order_number"],)).fetchone()
    assert copy["username"] == "boss" and "wrong client" in copy["reason"]
    assert [ln["sku"] for ln in copy["data"]["lines"]] == ["AE11248", "AE11538"]
    assert len(sheet.rows) == 2 and sheet.calls == 1                 # the sheet was not touched


def test_delete_from_platform_older_order_with_same_po_is_kept(db, products):
    """688 was a mistaken repeat of 634 (same client + PO). The user deleted 688's rows: 634 is an older order
    (lower number, higher up in the sheet), so it doesn't block. 688's own rows still there do block."""
    sheet = FakeSheet()
    sheet.next = 688
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)
    db.execute("UPDATE orders SET sheet_first_row = 3899 WHERE id = %s", (o["id"],)); db.commit()
    c, po = "G R Infraprojects Ltd", o["po_number"]
    with pytest.raises(OrderError, match="AEE/ORD/688: row 3899"):
        orders.delete_from_platform(db, o["id"], _log([(3668, "AEE/ORD/634", c, po), (3899, "AEE/ORD/688", c, po)]), ADMIN)
    assert orders.delete_from_platform(db, o["id"], _log([(3668, "AEE/ORD/634", c, po), (3669, "AEE/ORD/634", c, po)]), ADMIN)["deleted"]


def test_delete_from_platform_when_corrected_order_has_the_same_po(db, products):
    """Bug of 2026-12-09 (784 / 785): the wrong 784 was punched again corrected as 785 with the SAME client + PO, then
    784's rows were deleted by hand. 785 is a newer order punched here: it must not block deleting 784."""
    sheet = FakeSheet()
    sheet.next = 784
    wrong = orders.create_and_send(db, sheet, order(products), CLIENTS)
    sheet.next = 785
    right = orders.create_and_send(db, sheet, order(products), CLIENTS)    # same PO: stopped as a duplicate
    right = orders.send(db, sheet, right["id"], True)                      # Punch anyway
    assert right["order_number"] == "AEE/ORD/785"
    c, po = "G R Infraprojects Ltd", wrong["po_number"]
    rows = _log([(4001, "AEE/ORD/785", c, po), (4002, "AEE/ORD/785", c, po)])
    assert orders.delete_from_platform(db, wrong["id"], rows, ADMIN)["deleted"]
    # 785 itself is still in the sheet: it can't be deleted from the platform
    with pytest.raises(OrderError, match="still in Order_Log"):
        orders.delete_from_platform(db, right["id"], rows, ADMIN)


def test_delete_from_platform_a_reused_order_number_is_not_the_deleted_order(db, products):
    """688 (one client) was deleted from Order_Log; the sheet gave 688 to the next order of ANOTHER client.
    That new 688 must not block deleting the old one."""
    sheet = FakeSheet()
    sheet.next = 688
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)
    read = _log([(3899, "AEE/ORD/688", "APCO INFRATECH PVT LTD", "2100141196")])
    assert orders.delete_from_platform(db, o["id"], read, ADMIN)["deleted"]


def test_delete_from_platform_number_reused_by_the_same_client(db, products):
    """801 (PO A) was deleted from Order_Log by hand; the next order of the SAME client (PO B) got 801 again. Those
    rows are the new order's: the old 801 shows Not in Order_Log and can be deleted from the platform; the new one
    stays In Order_Log."""
    sheet = FakeSheet()
    sheet.next = 801
    old = orders.create_and_send(db, sheet, order(products, po_number="PO-A"), CLIENTS)
    sheet.next = 801
    new = orders.create_and_send(db, sheet, order(products, po_number="PO-B"), CLIENTS)
    assert old["order_number"] == new["order_number"] == "AEE/ORD/801"
    read = _log([(4501, "AEE/ORD/801", "G R Infraprojects Ltd", "PO-B"), (4502, "AEE/ORD/801", "G R Infraprojects Ltd", "PO-B")])
    read(db)
    db.execute("""INSERT INTO sync_status (name, last_ok_at) VALUES ('orderlog', now() + interval '1 minute')
                  ON CONFLICT (name) DO UPDATE SET last_ok_at = excluded.last_ok_at"""); db.commit()
    state = {r["id"]: r["in_sheet"] for r in orders.recent(db)}
    assert state == {old["id"]: False, new["id"]: True}
    assert orders.delete_from_platform(db, old["id"], read, ADMIN)["deleted"]
    with pytest.raises(OrderError, match="still in Order_Log"):
        orders.delete_from_platform(db, new["id"], read, ADMIN)


def test_client_and_po_changed_with_edit_in_order_log_is_still_this_order(db, products):
    """Edit in Order_Log changed BOTH the client and the PO (the platform's record keeps the punched ones): the rows
    are still this order's, so it is In Order_Log and Delete from platform refuses (review of 2026-12-11)."""
    sheet = FakeSheet()
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)
    for f, col, new in (("customer", "D", "NEW CLIENT LTD"), ("po_number", "E", "NEW-PO-9")):
        db.execute("""INSERT INTO sheet_edits (username, request_id, tab, sheet_row, col, field, ref, old_value, new_value, status)
                      VALUES ('boss', %s, 'Order_Log', 3899, %s, %s, %s, 'x', %s, 'written')""",
                   (uuid.uuid4(), col, f, o["order_number"], new))
    db.commit()
    read = _log([(3899, o["order_number"], "New Client Ltd", "NEW-PO-9")])
    read(db)
    db.execute("""INSERT INTO sync_status (name, last_ok_at) VALUES ('orderlog', now() + interval '1 minute')
                  ON CONFLICT (name) DO UPDATE SET last_ok_at = excluded.last_ok_at"""); db.commit()
    assert orders.recent(db)[0]["in_sheet"] is True
    with pytest.raises(OrderError, match="still in Order_Log"):
        orders.delete_from_platform(db, o["id"], read, ADMIN)
    # a change that was NOT written (refused by the sheet) does not count
    db.execute("UPDATE sheet_edits SET status = 'failed'"); db.commit()
    assert orders.recent(db)[0]["in_sheet"] is False


def test_only_a_punched_order_can_be_deleted_from_the_platform(db, products):
    sheet = FakeSheet()
    sheet.down = True
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)   # failed: never in the sheet
    with pytest.raises(OrderError, match="Only an order that was punched"):
        orders.delete_from_platform(db, o["id"], lambda conn: None, ADMIN)


def test_recent_says_if_the_order_is_in_order_log(db, products):
    """Recent orders: in_sheet True (with its rows) / False (read since, not there) / None (not read since punched)."""
    sheet = FakeSheet()
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)
    db.execute("DELETE FROM sync_status WHERE name = 'orderlog'"); db.commit()
    assert [(r["id"], r["in_sheet"]) for r in orders.recent(db)] == [(o["id"], None)]
    _log([(3899, o["order_number"], "G R Infraprojects Ltd", o["po_number"]),
          (3900, o["order_number"], "G R Infraprojects Ltd", o["po_number"])])(db)
    db.execute("""INSERT INTO sync_status (name, last_ok_at) VALUES ('orderlog', now() + interval '1 minute')
                  ON CONFLICT (name) DO UPDATE SET last_ok_at = excluded.last_ok_at"""); db.commit()
    r = orders.recent(db)[0]
    assert r["in_sheet"] is True and r["sheet_rows"] == "row 3899–3900"
    _log([])(db)
    assert orders.recent(db)[0]["in_sheet"] is False


def test_same_request_twice_is_one_order(db, products):
    sheet = FakeSheet()
    data = order(products)
    a = orders.create_and_send(db, sheet, data, CLIENTS)
    b = orders.create_and_send(db, sheet, data, CLIENTS)  # double-click / resend
    assert a["id"] == b["id"] and b["order_number"] == "AEE/ORD/656"
    assert sheet.calls == 1 and len(sheet.rows) == 2
    assert db.execute("SELECT count(*) AS n FROM orders").fetchone()["n"] == 1


def test_google_down_order_kept_and_retry_works(db, products):
    sheet = FakeSheet()
    sheet.down = True
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)
    assert o["status"] == "failed" and "Could not reach" in o["error"] and not o["duplicate_po"]
    assert len(o["lines"]) == 2 and sheet.rows == []          # saved here, nothing in the sheet
    sheet.down = False
    o = orders.send(db, sheet, o["id"])
    assert o["status"] == "sent" and o["order_number"] == "AEE/ORD/656" and o["error"] is None
    assert o["attempts"] == 2


def test_lost_answer_retry_never_adds_twice(db, products):
    sheet = FakeSheet()
    sheet.lose_answer = True
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)
    assert o["status"] == "failed"
    assert len(sheet.rows) == 2                               # it did reach the sheet
    o = orders.send(db, sheet, o["id"])
    assert o["status"] == "sent" and o["order_number"] == "AEE/ORD/656"
    assert len(sheet.rows) == 2                               # retry added nothing


def test_duplicate_po_asks_first(db, products):
    sheet = FakeSheet()
    orders.create_and_send(db, sheet, order(products), CLIENTS)
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)   # new order, same PO
    assert o["status"] == "failed" and o["duplicate_po"]
    assert "3400233539" in o["error"] and "AEE/ORD/656" in o["error"]
    assert len(sheet.rows) == 2
    o = orders.send(db, sheet, o["id"], confirm_duplicate_po=True)     # "Punch anyway"
    assert o["status"] == "sent" and o["order_number"] == "AEE/ORD/657" and not o["duplicate_po"]


def test_cancel_only_a_duplicate_po(db, products):
    sheet = FakeSheet()
    orders.create_and_send(db, sheet, order(products), CLIENTS)
    dup = orders.create_and_send(db, sheet, order(products), CLIENTS)
    assert orders.cancel(db, dup["id"])["status"] == "cancelled"
    with pytest.raises(OrderError) as e:
        orders.send(db, sheet, dup["id"])
    assert e.value.status_code == 409

    sheet.down = True
    failed = orders.create_and_send(db, sheet, order(products, po_number="999"), CLIENTS)
    with pytest.raises(OrderError) as e:                      # may be in the sheet: Retry, not cancel
        orders.cancel(db, failed["id"])
    assert e.value.status_code == 409


def test_an_order_being_sent_is_not_sent_twice(db, products):
    sheet = FakeSheet()
    sheet.down = True
    o = orders.create_and_send(db, sheet, order(products), CLIENTS)
    sheet.down = False
    db.execute("UPDATE orders SET status = 'sending', updated_at = now() WHERE id = %s", (o["id"],))
    db.commit()
    with pytest.raises(OrderError) as e:
        orders.send(db, sheet, o["id"])
    assert e.value.status_code == 409
    # stuck for more than 3 minutes (server stopped mid-way): can be sent again
    db.execute("UPDATE orders SET updated_at = now() - interval '5 minutes' WHERE id = %s", (o["id"],))
    db.commit()
    assert orders.send(db, sheet, o["id"])["status"] == "sent"


def test_every_problem_is_listed_and_nothing_saved(db, products):
    bad = order(products, customer="Unknown Co", po_number="  ", order_date=TODAY + timedelta(days=1),
                lines=[
                    {"product_id": products["nosku"], "received_qty": Decimal("1"), "unit_price": Decimal("1")},
                    {"product_id": products["old"], "received_qty": Decimal("1"), "unit_price": Decimal("1")},
                    {"product_id": 999999, "received_qty": Decimal("1"), "unit_price": Decimal("1")},
                    {"product_id": products["segment"], "received_qty": Decimal("0"), "unit_price": Decimal("-1")},
                    {"product_id": products["segment"], "received_qty": Decimal("1"), "unit_price": Decimal("1")},
                    {"product_id": products["bolt"], "received_qty": Decimal("1.2345"), "unit_price": Decimal("1.234")},
                ])
    with pytest.raises(OrderError) as e:
        orders.create_and_send(db, FakeSheet(), bad, CLIENTS)
    p = " | ".join(e.value.problems)
    for expected in ['Client "Unknown Co" is not in the Client Name list', "PO Number is required",
                     "Order Date can't be in the future", "Item 1: NO.SKU.PART has no SKU code",
                     "Item 2: pick a product", "Item 3: pick a product",
                     "Item 4 (AE11248): Order Received Qty must be more than 0",
                     "Item 4 (AE11248): Unit Price can't be negative",
                     "Item 6 (AE11538): Order Received Qty can have at most 3 decimals",
                     "Item 6 (AE11538): Unit Price can have at most 2 decimals"]:
        assert expected in p, expected
    assert "Item 5" not in p  # the same product on two lines is allowed
    assert db.execute("SELECT count(*) AS n FROM orders").fetchone()["n"] == 0


def test_same_product_on_two_lines_is_allowed(db, products):
    sheet = FakeSheet()
    two = order(products, lines=[
        {"product_id": products["segment"], "received_qty": Decimal("2"), "unit_price": Decimal("1200")},
        {"product_id": products["segment"], "received_qty": Decimal("4"), "unit_price": Decimal("1150")},
    ])
    o = orders.create_and_send(db, sheet, two, CLIENTS)
    assert o["status"] == "sent" and len(o["lines"]) == 2
    assert [(ln["received_qty"], ln["unit_price"]) for ln in o["lines"]] == [(2, 1200), (4, 1150)]


def test_dates_and_items_are_required(db, products):
    with pytest.raises(OrderError) as e:
        orders.create_and_send(db, FakeSheet(), order(products, po_date=TODAY, order_date=TODAY - timedelta(days=1),
                                                      lines=[]), CLIENTS)
    assert "PO Date can't be after the Order Date." in e.value.problems
    assert "Add at least one item." in e.value.problems


def test_client_list_falls_back_to_last_known(db):
    sheet = FakeSheet()
    assert orders.client_names(sheet) == {"clients": CLIENTS, "stale": False}
    sheet.down = True
    assert orders.client_names(sheet, refresh=True) == {"clients": CLIENTS, "stale": True}
    orders.clear_client_cache()
    with pytest.raises(OrderSheetError):
        orders.client_names(sheet)


def test_refused_order_can_be_corrected_and_client_spelling(db, products):
    """The script REFUSED the order (its checks run before writing): it can be cancelled and the form punched again
    corrected. Lost answers / unreachable sheet: only Retry. The client is matched like the page does."""
    from app.order_sheet import OrderSheetRefused
    sheet = FakeSheet()

    def refuse(request_id, order, confirm):
        sheet.calls += 1
        raise OrderSheetRefused('Client "G R Infraprojects Ltd" is not in the Client Name list.')
    sheet.punch = refuse
    o = orders.create_and_send(db, sheet, order(products, customer="g.r. infraprojects ltd"), CLIENTS)
    assert o["customer"] == "G R Infraprojects Ltd"                       # dots / capitals don't count: list spelling
    assert o["status"] == "failed" and o["error"].startswith(orders.REFUSED)
    assert orders.cancel(db, o["id"])["status"] == "cancelled"            # nothing was added: may be corrected
    # an unreachable sheet (maybe written): no cancel, only Retry
    sheet2 = FakeSheet()
    sheet2.down = True
    o2 = orders.create_and_send(db, sheet2, order(products), CLIENTS)
    assert o2["status"] == "failed"
    with pytest.raises(OrderError, match="use Retry"):
        orders.cancel(db, o2["id"])
    with pytest.raises(OrderError, match="not in the Client Name list"):
        orders.create_and_send(db, FakeSheet(), order(products, customer="G R Infra"), CLIENTS)


def test_add_new_client(db, products):
    sheet = FakeSheet()
    # already in the list, written differently: nothing written, the list's spelling is used
    r = orders.add_client(sheet, "  knowteq   equipcare llp. ")
    assert r == {"name": "KNOWTEQ EQUIPCARE LLP", "added": False, "clients": CLIENTS} and sheet.added_clients == []
    # a new one: appended once, and the list has it at once (no 10-minute wait)
    r = orders.add_client(sheet, "Shree  Ram Earthmovers")
    assert r["added"] and r["name"] == "Shree Ram Earthmovers" and sheet.added_clients == ["Shree Ram Earthmovers"]
    assert "Shree Ram Earthmovers" in orders.client_names(sheet)["clients"]
    assert orders.add_client(sheet, "SHREE RAM EARTHMOVERS")["added"] is False and len(sheet.added_clients) == 1
    # an order can now be punched for the new client
    res = orders.create_and_send(db, sheet, order(products, customer="Shree Ram Earthmovers"), orders.client_names(sheet)["clients"])
    assert res["status"] == "sent" and sheet.last_order["customer"] == "Shree Ram Earthmovers"
    # refused: empty, a formula, too long, only signs; the sheet down -> "NOT added"
    for bad, msg in [("", "Type the client name"), ("=HYPERLINK(1)", "can't start"), ("x" * 121, "too long"), ("...", "letters or digits")]:
        with pytest.raises(OrderError, match=msg):
            orders.add_client(sheet, bad)
    sheet.down = True
    with pytest.raises(OrderError, match="NOT added"):
        orders.add_client(sheet, "Another New Client")


# ---------- talking to the Apps Script ----------
class _Resp:
    def __init__(self, status=200, body=None, text=None):
        self.status_code, self._body, self._text = status, body, text

    def json(self):
        if self._text is not None:
            raise ValueError("not json")
        return self._body


def test_order_sheet_reads_answers(monkeypatch):
    sent = {}

    def fake_post(url, json=None, timeout=None):
        sent.update(url=url, body=json)
        return _Resp(body={"status": "ok", "order_number": "AEE/ORD/700", "rows": 1, "first_row": 9})
    monkeypatch.setattr("app.order_sheet.requests.post", fake_post)
    s = OrderSheet("https://script.example/exec", token="pw")
    assert s.punch("abc", {"x": 1}, False)["order_number"] == "AEE/ORD/700"
    assert sent["body"] == {"action": "punch", "request_id": "abc", "order": {"x": 1},
                            "confirm_duplicate_po": False, "token": "pw"}
    s.add_client("New Co")
    assert sent["body"] == {"action": "add_client", "name": "New Co", "token": "pw"}
    monkeypatch.setattr("app.order_sheet.requests.post", lambda *a, **k: _Resp(body={"status": "error", "message": "Unknown action."}))
    with pytest.raises(OrderSheetError, match="must be updated"):          # the old script: a clear message
        s.add_client("New Co")

    monkeypatch.setattr("app.order_sheet.requests.post", lambda *a, **k: _Resp(text="<html>Sign in</html>"))
    with pytest.raises(OrderSheetError, match="Who has access: Anyone"):
        s.punch("abc", {}, False)
    monkeypatch.setattr("app.order_sheet.requests.post",
                        lambda *a, **k: _Resp(body={"status": "error", "message": "Client X is not in the list."}))
    with pytest.raises(OrderSheetError, match="Client X"):
        s.punch("abc", {}, False)
    monkeypatch.setattr("app.order_sheet.requests.get", lambda *a, **k: _Resp(status=500, body={}))
    with pytest.raises(OrderSheetError, match="HTTP 500"):
        s.clients()


def test_not_connected_is_explained(monkeypatch):
    monkeypatch.delenv("ORDER_SCRIPT_URL", raising=False)
    with pytest.raises(OrderSheetNotConfigured, match="ORDER_SCRIPT_URL"):
        get_order_sheet()
    from app.api import app
    r = TestClient(app).get("/orders/clients")
    assert r.status_code == 503 and "ORDER_SCRIPT_URL" in r.json()["detail"]


# ---------- through the API (what the page sends) ----------
def test_punch_through_the_api(monkeypatch, test_db_url, db, products):
    sheet = FakeSheet()
    monkeypatch.setattr("app.api.get_order_sheet", lambda: sheet)
    monkeypatch.setattr("app.api.connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    from app.api import app
    client = TestClient(app)
    body = {"request_id": str(uuid.uuid4()), "customer": "KNOWTEQ EQUIPCARE LLP", "po_number": "4050196115",
            "po_date": (TODAY - timedelta(days=3)).isoformat(), "order_date": TODAY.isoformat(),
            "lines": [{"product_id": products["segment"], "received_qty": "1", "quoted_qty": "1", "unit_price": "25000"}]}
    r = client.post("/orders", json=body)
    assert r.status_code == 200, r.text
    o = r.json()
    assert o["status"] == "sent" and o["order_number"] == "AEE/ORD/656" and o["enquiry_number"] == "AEE/ENQ/NA"
    assert client.get("/orders").json()["orders"][0]["order_number"] == "AEE/ORD/656"
    assert client.get(f"/orders/{o['id']}").json()["lines"][0]["sku"] == "AE11248"

    bad = dict(body, request_id=str(uuid.uuid4()), customer="Nobody")
    r = client.post("/orders", json=bad)
    assert r.status_code == 422 and any("Nobody" in p for p in r.json()["detail"]["problems"])
    assert client.get("/orders/999999").status_code == 404
