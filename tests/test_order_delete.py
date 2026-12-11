"""Delete item / Delete whole order (the user's decision of 2026-12-08), through fake sheet scripts.

The test data (tests/test_dashboard.py): In/Out (Manual)1 rows 2-18, Order_Log rows 2-4:
  row 2  AEE/ORD/1 AE1 x 10 (sent 5: In/Out row 11 by PO "PO-77" (3), row 12 by client name (2))
  row 3  AEE/ORD/1 AE2 x 2  (sent 2: In/Out rows 14 and 18, by client name)
  row 4  AEE/ORD/2 AE3 x 1  (nothing sent)
"""
import json
import uuid
from datetime import date

import pytest

from app import order_delete as od
from app import sheet_edit as se
from app.edit_story import actions
from app.order_sheet import OrderSheetError
from app import dashboard as dash
from app import stock_sync
from tests.test_dashboard import IMPORT, MANUAL, OL_HEAD, ORDERS, data, m, ol  # noqa: F401  (data = the fixture)

ADMIN = {"username": "boss", "full_name": "Boss", "role": "admin"}
STAFF = {"username": "ramesh", "full_name": "Ramesh", "role": "staff"}
TODAY = date(2026, 11, 26)


class FakeSheet:
    def __init__(self, *answers):
        self.calls, self.checks, self.answers = [], [], list(answers)

    def delete_rows(self, rid, rows, check_only=False):
        (self.checks if check_only else self.calls).append((rid, rows))
        if self.answers:
            a = self.answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        return {"status": "ok", "rows": len(rows)}


def rid():
    return str(uuid.uuid4())


def moves(db):
    return [(r["sheet_row"], r["sku"], r["direction"], r["qty_text"]) for r in db.execute(
        "SELECT * FROM stock_moves WHERE source = 'manual' ORDER BY sheet_row").fetchall()]


def lines(db):
    return [(r["sheet_row"], r["order_number"], r["sku"]) for r in db.execute(
        "SELECT * FROM order_log_lines ORDER BY sheet_row").fetchall()]


def run(db, body, user=ADMIN, ol=None, pk=None):
    ol, pk = ol or FakeSheet(), pk or FakeSheet()
    out = od.delete(db, lambda: ol, lambda: pk, body, user, TODAY)
    return out, ol, pk


def test_preview_lists_the_out_rows(data):
    p = od.preview(data, "aee/ord/1", [2], False, ADMIN, TODAY)
    assert p["order_number"] == "AEE/ORD/1" and p["can_delete"] and not p["problems"] and p["remaining"] == 1
    assert [(i["row"], i["sku"], i["qty"]) for i in p["items"]] == [(2, "AE1", 10)]
    assert [(o["row"], o["sku"], o["qty"], o["po"], o["how"], o["for_rows"]) for o in p["out_rows"]] == [
        (11, "AE1", 3, "PO-77", "client name", [2]), (12, "AE1", 2, "BY MAIL", "client name", [2])]
    # found by the client name ("PO-77" is too short to be a PO match): shown, not ticked at first
    assert [(o["sure"], o["shared"], o["note"]) for o in p["out_rows"]] == [
        (False, False, "check: found by the client name, not the PO number")] * 2
    assert p["stock_back"] == []
    w = od.preview(data, "AEE/ORD/1", None, True, ADMIN, TODAY)
    assert [o["row"] for o in w["out_rows"]] == [11, 12, 14, 18] and w["remaining"] == 0
    assert w["stock_back"] == []
    with pytest.raises(se.EditError):
        od.preview(data, "AEE/ORD/1", [4], False, ADMIN, TODAY)        # row 4 is another order's
    assert not od.preview(data, "AEE/ORD/1", [2], False, STAFF, TODAY)["can_delete"]   # staff: today / yesterday only


def test_delete_one_item_and_its_out_rows(data):
    before = moves(data)
    r = rid()
    body = {"request_id": r, "order_number": "AEE/ORD/1", "rows": [2], "reason": "mistake",
            "out_rows": [11, 12], "confirm_rows": [2]}
    out, ol, pk = run(data, body)
    assert out == {"status": "ok", "order_rows": 1, "out_rows": 2, "out_left": 0}
    # Order_Log checked first (check_only), then the Out rows (checked: SKU, Out, date, qty, PO, client), then Order_Log
    want_ol = (str(uuid.uuid5(uuid.UUID(r), "orderlog")), [{"row": 2, "expect": {"B": "AEE/ORD/1", "H": "AE1", "L": "10"}}])
    assert ol.checks == [want_ol] and ol.calls == [want_ol]
    assert pk.calls == [(str(uuid.uuid5(uuid.UUID(r), "inout")), [
        {"row": 11, "expect": {"B": "AE1", "C": "Out", "D": "05/11/2026", "E": "3", "J": "PO-77", "K": "Big Customer Pvt Ltd"}},
        {"row": 12, "expect": {"B": "AE1", "C": "Out", "D": "06/11/2026", "E": "2", "J": "BY MAIL", "K": "BIG CUSTOMER LTD"}}])]
    # the copies: the rows are gone, the rows under them moved up (as in the sheet)
    assert moves(data) == [(n - (2 if n > 12 else 0), *rest) for n, *rest in before if n not in (11, 12)]
    assert lines(data) == [(2, "AEE/ORD/1", "AE2"), (3, "AEE/ORD/2", "AE3")]
    # a copy of every row, and Edit history
    kept = data.execute("SELECT what, sheet_row, sku, reason FROM deleted_rows ORDER BY id").fetchall()
    assert [(k["what"], k["sheet_row"], k["sku"]) for k in kept] == [
        ("In/Out (Manual)1", 11, "AE1"), ("In/Out (Manual)1", 12, "AE1"), ("Order_Log", 2, "AE1")]
    assert kept[0]["reason"] == "Deleted: Punched by mistake / punched twice"
    h = se.history(data, ref="AEE/ORD/1")
    assert {(x["tab"], x["row"], x["field"], x["status"], x["can_undo"]) for x in h} == {
        ("In/Out (Manual)1", 11, "deleted", "written", False), ("In/Out (Manual)1", 12, "deleted", "written", False),
        ("Order_Log", 2, "deleted", "written", False)}
    assert any("Out AE1 × 3 on 05/11/2026 · PO PO-77" in x["old"] for x in h)
    cards = actions(data, ref="AEE/ORD/1")["actions"]
    titles = {c["title"] for c in cards}
    assert titles == {"deleted item of order AEE/ORD/1", "deleted the Out rows of order AEE/ORD/1"}
    # the same Delete again (a lost answer): nothing is sent again
    again, ol2, pk2 = run(data, body)
    assert again["already"] and not ol2.calls and not pk2.calls


def test_what_was_shown_is_what_goes(data):
    body = {"request_id": rid(), "order_number": "AEE/ORD/1", "rows": [2], "reason": "mistake",
            "out_rows": [11], "confirm_rows": [2]}            # the page showed one Out row, there are two now
    with pytest.raises(se.EditError) as e:
        run(data, body)
    assert e.value.status_code == 409 and e.value.extra["code"] == "changed"
    assert not data.execute("SELECT 1 FROM sheet_edits").fetchone()


def test_out_row_shared_with_another_order_stays_a_return_blocks(data):
    # ORD/1 AE1 now 2: In/Out row 11 (3 × AE1, PO-77) gives 2 to it and 1 to a new ORD/3 with the same PO
    data.execute("UPDATE order_log_lines SET ordered_qty = 2 WHERE sheet_row = 2")
    data.execute("""INSERT INTO order_log_lines (sheet_row, order_number, order_date, customer, po_number, sku, ordered_qty,
                    unit_price, status) VALUES (5, 'AEE/ORD/3', '2026-11-02', 'BIG CUSTOMER LTD', 'PO-77', 'AE1', 1, 10, '')""")
    data.commit()
    p = od.preview(data, "AEE/ORD/1", [2], False, ADMIN, TODAY)
    assert not p["problems"]               # no longer a block: that Out row can't be ticked, it stays
    o11 = next(o for o in p["out_rows"] if o["row"] == 11)
    assert o11["shared"] and not o11["sure"] and "also counts for AEE/ORD/3" in o11["note"]
    shown = [o["row"] for o in p["out_rows"]]
    ol, pk = FakeSheet(), FakeSheet()
    with pytest.raises(se.EditError) as e:      # ticked anyway (an old page): nothing goes
        od.delete(data, lambda: ol, lambda: pk, {"request_id": rid(), "order_number": "AEE/ORD/1", "rows": [2],
                                                 "reason": "mistake", "out_rows": [11], "shown_out": shown,
                                                 "confirm_rows": [2]}, ADMIN, TODAY)
    assert "Nothing was deleted" in str(e.value) and not ol.calls and not pk.calls
    # not ticked: the Order_Log row goes, row 11 stays (it now counts for AEE/ORD/3 only)
    out, ol, pk = run(data, {"request_id": rid(), "order_number": "AEE/ORD/1", "rows": [2], "reason": "mistake",
                             "out_rows": [], "shown_out": shown, "confirm_rows": [2]})
    assert out["order_rows"] == 1 and out["out_rows"] == 0 and not pk.calls and not ol.checks
    assert 11 in [r[0] for r in moves(data)]
    # a return of the item
    data.execute("""INSERT INTO order_returns (order_number, items, request_id) VALUES ('AEE/ORD/2', %s, %s)""",
                 (json.dumps([{"sku": "AE3", "qty": 1}]), uuid.uuid4()))
    data.commit()
    assert "has a return" in od.preview(data, "AEE/ORD/2", None, True, ADMIN, TODAY)["problems"][0]


def test_whole_order_and_the_platform_records(data):
    o = data.execute("""INSERT INTO orders (request_id, status, order_number, order_date, customer, po_number, po_date,
                        enquiry_number, sheet_first_row) VALUES (%s, 'sent', 'AEE/ORD/1', '2026-11-01', 'BIG CUSTOMER LTD',
                        'PO-77', '2026-11-01', '', 2) RETURNING id""", (uuid.uuid4(),)).fetchone()["id"]
    data.execute("""INSERT INTO order_lines (order_id, line_no, sku, part_number, quoted_qty, received_qty, unit_price)
                    VALUES (%s, 1, 'AE1', 'P-AE1', 10, 10, 10), (%s, 2, 'AE2', 'P-AE2', 2, 2, 10)""", (o, o))
    o2 = data.execute("""INSERT INTO orders (request_id, status, order_number, order_date, customer, po_number, po_date,
                         enquiry_number, sheet_first_row) VALUES (%s, 'sent', 'AEE/ORD/2', '2026-11-20', 'OTHER CO',
                         '4500123', '2026-11-20', '', 4) RETURNING id""", (uuid.uuid4(),)).fetchone()["id"]
    # an OLD order 1 of another client (deleted from the sheet earlier; the sheet gave its number to this order 1):
    # another order, it stays (bug found 2026-12-11)
    old1 = data.execute("""INSERT INTO orders (request_id, status, order_number, order_date, customer, po_number, po_date,
                          enquiry_number, warning) VALUES (%s, 'cancelled', 'AEE/ORD/1', '2026-10-01', 'OLD CLIENT',
                          'OLD-PO', '2026-10-01', '', 'Deleted from Order_Log') RETURNING id""", (uuid.uuid4(),)).fetchone()["id"]
    # the picklist of ORD/1 wrote In/Out row 18 (AE2); another order's picklist further down moves up
    data.execute("""INSERT INTO picklists (request_id, status, order_number, customer, pick_date, items, first_row, rows)
                    VALUES (%s, 'sent', 'AEE/ORD/1', 'BIG CUSTOMER LTD', '2026-11-15', %s, 18, 1),
                           (%s, 'sent', 'AEE/ORD/9', 'X', '2026-11-15', '[]', 20, 1)""",
                 (uuid.uuid4(), json.dumps([{"sku": "AE2", "qty": "1"}]), uuid.uuid4()))
    data.execute("INSERT INTO order_line_decisions (order_number, sku, decision) VALUES ('AEE/ORD/1', 'AE1', 'closed')")
    data.commit()
    with pytest.raises(se.EditError):         # a whole order: only the whole-order reasons ("Client removed this item": no)
        run(data, {"request_id": rid(), "order_number": "AEE/ORD/1", "whole": True, "reason": "item_removed"})
    p = od.preview(data, "AEE/ORD/1", None, True, ADMIN, TODAY)
    assert [o["row"] for o in p["out_rows"] if o["sure"]] == [18]        # written by its picklist: ticked at first
    assert "this order's picklist" in p["out_rows"][-1]["how"]
    out, ol, pk = run(data, {"request_id": rid(), "order_number": "AEE/ORD/1", "whole": True, "reason": "other",
                             "note": "punched for the wrong client", "out_rows": [11, 12, 14, 18], "confirm_rows": [2, 3]})
    assert out == {"status": "ok", "order_rows": 2, "out_rows": 4, "out_left": 0}
    assert [r["row"] for r in ol.calls[0][1]] == [2, 3] and [r["row"] for r in pk.calls[0][1]] == [11, 12, 14, 18]
    assert lines(data) == [(2, "AEE/ORD/2", "AE3")]
    assert not data.execute("SELECT 1 FROM orders WHERE id = %s", (o,)).fetchone()
    assert data.execute("SELECT 1 FROM orders WHERE id = %s", (old1,)).fetchone()
    assert data.execute("SELECT sheet_first_row FROM orders WHERE id = %s", (o2,)).fetchone()["sheet_first_row"] == 2
    assert [(p["order_number"], p["first_row"]) for p in data.execute("SELECT * FROM picklists").fetchall()] == [("AEE/ORD/9", 16)]
    assert not data.execute("SELECT 1 FROM order_line_decisions").fetchone()
    kept = {k["what"] for k in data.execute("SELECT what FROM deleted_rows").fetchall()}
    assert kept == {"Order_Log", "In/Out (Manual)1", "orders", "picklists", "order_line_decisions"}
    assert actions(data, ref="AEE/ORD/1")["actions"][0]["title"] == "deleted the whole order AEE/ORD/1"


def test_whole_order_with_client_and_po_changed_removes_the_platform_record(data):
    """The punched record says OLD CLIENT / OLD-PO; Edit in Order_Log changed both to what Order_Log row 4 now has
    (AEE/ORD/2): the whole-order delete still removes the record (review of 2026-12-11)."""
    o = data.execute("""INSERT INTO orders (request_id, status, order_number, order_date, customer, po_number, po_date,
                        enquiry_number, sheet_first_row, created_at) VALUES (%s, 'sent', 'AEE/ORD/2', '2026-11-20',
                        'OLD CLIENT', 'OLD-PO', '2026-11-20', '', 4, now() - interval '1 day') RETURNING id""",
                     (uuid.uuid4(),)).fetchone()["id"]
    r4 = data.execute("SELECT customer, po_number FROM order_log_lines WHERE sheet_row = 4").fetchone()
    for f, col, new in (("customer", "D", r4["customer"]), ("po_number", "E", r4["po_number"])):
        data.execute("""INSERT INTO sheet_edits (username, request_id, tab, sheet_row, col, field, ref, old_value, new_value, status)
                        VALUES ('boss', %s, 'Order_Log', 4, %s, %s, 'AEE/ORD/2', 'x', %s, 'written')""", (uuid.uuid4(), col, f, new))
    data.commit()
    out, ol, pk = run(data, {"request_id": rid(), "order_number": "AEE/ORD/2", "whole": True, "reason": "other",
                             "note": "wrong", "out_rows": [], "confirm_rows": [4]})
    assert out["order_rows"] == 1
    assert not data.execute("SELECT 1 FROM orders WHERE id = %s", (o,)).fetchone()


def test_order_log_fails_after_the_out_rows(data):
    body = {"request_id": rid(), "order_number": "AEE/ORD/1", "rows": [3], "reason": "item_removed",
            "out_rows": [14, 18], "confirm_rows": [3]}
    with pytest.raises(se.EditError) as e:
        run(data, body, ol=FakeSheet({"status": "ok", "check_only": True}, OrderSheetError("refused")))
    assert "Out rows were deleted from In/Out, but the Order_Log rows were NOT" in str(e.value)
    assert e.value.extra["code"] == "partial"          # the page keeps the same request id
    assert [r[0] for r in moves(data)].count(14) == 1 and len(moves(data)) == len(MANUAL) - 1 - 2
    # Delete again: the Out rows are not sent again, the Order_Log row goes
    out, ol, pk = run(data, body)
    assert out["order_rows"] == 1 and out["out_rows"] == 0 and not pk.calls and len(ol.calls) == 1
    assert lines(data) == [(2, "AEE/ORD/1", "AE1"), (3, "AEE/ORD/2", "AE3")]


def test_sheet_changed_meanwhile_deletes_nothing(data):
    body = {"request_id": rid(), "order_number": "AEE/ORD/2", "whole": True, "reason": "mistake", "confirm_rows": [4]}
    with pytest.raises(se.EditError) as e:
        run(data, body, ol=FakeSheet({"status": "changed", "mismatches": ["row 4 column H: the sheet has AE9"]}))
    assert e.value.status_code == 409 and lines(data)[-1] == (4, "AEE/ORD/2", "AE3")
    assert {x["status"] for x in se.history(data, ref="AEE/ORD/2")} == {"changed"}


def test_order_log_checked_before_any_out_row_goes(data):
    """An old PlatformApi.gs (no delete_rows) or a changed Order_Log row: nothing at all is deleted."""
    before = moves(data)
    body = {"request_id": rid(), "order_number": "AEE/ORD/1", "rows": [3], "reason": "item_removed",
            "out_rows": [14, 18], "confirm_rows": [3]}
    with pytest.raises(se.EditError) as e:
        run(data, body, ol=FakeSheet(OrderSheetError("update PlatformApi.gs")))
    assert "Nothing was deleted" in str(e.value) and moves(data) == before
    pk = FakeSheet()
    with pytest.raises(se.EditError) as e:
        run(data, {**body, "request_id": rid()}, ol=FakeSheet({"status": "changed", "mismatches": ["row 3 column H"]}), pk=pk)
    assert e.value.extra["code"] == "changed" and not pk.calls and moves(data) == before
    assert not data.execute("SELECT 1 FROM sheet_edits").fetchone()


def test_po_match_ticked_and_unticked_rows_stay(data):
    # ORD/2 (PO 4500123, OTHER CO): an Out row with its PO is surely its delivery
    dash.sync_moves(data, manual=MANUAL + [m("AE3", "Out", "21/11/2026", "1", "OTHER CO", "4500123", "AEE/9/26-27")],
                    imported=IMPORT)
    p = od.preview(data, "AEE/ORD/2", None, True, ADMIN, TODAY)
    assert [(o["row"], o["sure"], o["how"], o["note"]) for o in p["out_rows"]] == [(19, True, "PO number", "")]
    assert p["stock_back"] == [{"sku": "AE3", "qty": 1}]
    # ORD/1 AE1: only row 11 ticked, row 12 stays
    out, ol, pk = run(data, {"request_id": rid(), "order_number": "AEE/ORD/1", "rows": [2], "reason": "mistake",
                             "out_rows": [11], "shown_out": [11, 12], "confirm_rows": [2]})
    assert out == {"status": "ok", "order_rows": 1, "out_rows": 1, "out_left": 1}
    assert [r["row"] for r in pk.calls[0][1]] == [11] and (11, "AE1", "Out", "2") in moves(data)   # row 12 moved up


def test_other_row_numbers_follow(data):
    """Edit history, local purchases and kits point at In/Out / Order_Log rows: the rows under a deleted row move up;
    a change made on a deleted row can't be undone any more (and is not shown as undone)."""
    e_del = se._log(data, uuid.uuid4(), ADMIN, se.ORDER_TAB, 2, "M", "unit_price", "AEE/ORD/1", "AE1", "9", "10")
    e_low = se._log(data, uuid.uuid4(), ADMIN, se.ORDER_TAB, 4, "M", "unit_price", "AEE/ORD/2", "AE3", "9", "10")
    e_out = se._log(data, uuid.uuid4(), ADMIN, se.INOUT_TAB, 14, "N", "unit_price", "AEE/ORD/1", "AE2", "", "5")
    data.execute("UPDATE sheet_edits SET status = 'written'")
    data.execute("""INSERT INTO local_purchase_entries (request_id, status, party, invoice_no, invoice_date, items, first_row, rows)
                    VALUES (%s, 'sent', 'TAYAL', 'T/1', '2026-11-20', '[]', 15, 2)""", (uuid.uuid4(),))
    data.execute("""INSERT INTO bom_kits (request_id, status, parent_sku, quantity, kit_date, children, out_first_row)
                    VALUES (%s, 'sent', 'KIT1', 1, '2026-11-20', '[]', 17)""", (uuid.uuid4(),))
    data.commit()
    run(data, {"request_id": rid(), "order_number": "AEE/ORD/1", "rows": [2], "reason": "mistake",
               "out_rows": [11, 12], "confirm_rows": [2]})
    row = {r["id"]: r for r in data.execute("SELECT * FROM sheet_edits WHERE id = ANY(%s)", ([e_del, e_low, e_out],)).fetchall()}
    assert row[e_low]["sheet_row"] == 3 and row[e_low]["undone_by"] is None
    assert row[e_out]["sheet_row"] == 12 and row[e_out]["undone_by"] is None
    assert row[e_del]["sheet_row"] == 2 and row[e_del]["undone_by"] is not None
    card = next(c for c in actions(data, ref="AEE/ORD/1")["actions"] if c["request_id"] == str(row[e_del]["request_id"]))
    assert card["undone"] is None and not card["partly_undone"] and not card["can_undo"]
    assert data.execute("SELECT first_row FROM local_purchase_entries").fetchone()["first_row"] == 13
    assert data.execute("SELECT out_first_row FROM bom_kits").fetchone()["out_first_row"] == 15


def test_no_sheet_read_meanwhile(data, monkeypatch):
    monkeypatch.setattr(od, "LOCK_WAIT_SECONDS", 0.1)
    stock_sync._run_lock.acquire()
    try:
        with pytest.raises(se.EditError) as e:
            run(data, {"request_id": rid(), "order_number": "AEE/ORD/2", "whole": True, "reason": "mistake",
                       "confirm_rows": [4]})
    finally:
        stock_sync._run_lock.release()
    assert e.value.extra["code"] == "busy" and lines(data)[-1] == (4, "AEE/ORD/2", "AE3")
