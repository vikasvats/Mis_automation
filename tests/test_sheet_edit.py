"""Edits from the platform: punched orders (Order_Log) and NEED INVOICE purchases (In/Out), through fake sheet scripts."""
import uuid
from datetime import date

import pytest

from app import dashboard as d
from app import sheet_edit as se
from app.local_purchase_sheet import LocalPurchaseSheetNoAnswer
from app.order_sheet import OrderSheetError, OrderSheetNoAnswer
from tests.test_dashboard import IMPORT, MANUAL, OL_HEAD, ORDERS, data, ol  # noqa: F401  (data = the fixture)

ADMIN = {"username": "boss", "full_name": "Boss", "role": "admin"}
STAFF = {"username": "ramesh", "full_name": "Ramesh", "role": "staff"}
STAFF2 = {"username": "suresh", "full_name": "Suresh", "role": "staff"}
TODAY = date(2026, 11, 26)          # AEE/ORD/2 is dated 20/11: only an admin may change it today
ON_21 = date(2026, 11, 21)          # ... and staff may on 21/11 (the day after)


class FakeSheet:
    """Records what is sent; answers 'ok' unless told otherwise (an answer or an exception per call)."""
    def __init__(self, *answers):
        self.calls, self.answers = [], list(answers)

    def _next(self, default):
        if self.answers:
            a = self.answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        return default

    def edit(self, rid, *args):
        rows = args[-1]
        self.calls.append(("edit", rid, *args))
        return self._next({"status": "ok", "cells": sum(len(r["set"]) for r in rows), "rows": len(rows)})

    def add_items(self, rid, order_number, source_row, items):
        self.calls.append(("add", rid, order_number, source_row, items))
        return self._next({"status": "ok", "first_row": 5, "rows": len(items)})


@pytest.fixture(autouse=True)
def _k_unknown(request):
    """The tests below were written before column K (quoted qty) was copied: K is blanked for them, so they keep checking
    only what they are about. test_quoted_qty_follows_the_qty checks K itself."""
    if "data" in request.fixturenames and request.node.name != "test_quoted_qty_follows_the_qty":
        db = request.getfixturevalue("data")
        db.execute("UPDATE order_log_lines SET quoted_qty = NULL")
        db.commit()


def rid():
    return str(uuid.uuid4())


def test_quoted_qty_follows_the_qty(data):
    assert line(data, 4)["quoted_qty"] == 1                     # read from the "quoted qty" column (K = L as punched)
    sheet = FakeSheet()
    r = rid()
    out = se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r, "lines": [{"row": 4, "qty": 5}]}, ADMIN, TODAY)
    assert out["cells"] == 2
    assert sheet.calls[-1][2] == [{"row": 4, "expect": {"B": "AEE/ORD/2", "H": "AE3", "K": "1", "L": "1"},
                                   "set": {"K": 5.0, "L": 5.0}}]
    assert (line(data, 4)["quoted_qty"], line(data, 4)["ordered_qty"]) == (5, 5)
    assert {(x["field"], x["old"], x["new"]) for x in se.history(data, ref="AEE/ORD/2")} == {
        ("quoted_qty", "1", "5"), ("qty", "1", "5")}
    # undo puts both back
    se.undo(data, r, ADMIN, lambda: sheet, None, TODAY)
    assert sheet.calls[-1][2] == [{"row": 4, "expect": {"B": "AEE/ORD/2", "H": "AE3", "K": "5", "L": "5"},
                                   "set": {"K": 1.0, "L": 1.0}}]
    assert (line(data, 4)["quoted_qty"], line(data, 4)["ordered_qty"]) == (1, 1)
    # K different from L (quoted 8, client ordered 1): a real difference, K stays
    data.execute("UPDATE order_log_lines SET quoted_qty = 8 WHERE sheet_row = 4")
    data.commit()
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "qty": 2}]}, ADMIN, TODAY)
    assert sheet.calls[-1][2][0]["set"] == {"L": 2.0} and "K" not in sheet.calls[-1][2][0]["expect"]
    assert line(data, 4)["quoted_qty"] == 8
    # a price-only change never touches K
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "unit_price": 11}]}, ADMIN, TODAY)
    assert sheet.calls[-1][2][0]["set"] == {"M": 11.0}
    # a Save from before K was copied (K unknown, so not written), K then typed by hand to match: undo brings K back too
    data.execute("UPDATE order_log_lines SET quoted_qty = NULL, ordered_qty = 2 WHERE sheet_row = 4")
    data.commit()
    r3 = rid()
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r3, "lines": [{"row": 4, "qty": 7}]}, ADMIN, TODAY)
    assert sheet.calls[-1][2][0]["set"] == {"L": 7.0}
    data.execute("UPDATE order_log_lines SET quoted_qty = 7 WHERE sheet_row = 4")
    data.commit()
    assert se.undo(data, r3, ADMIN, lambda: sheet, None, TODAY)["cells"] == 2
    assert sheet.calls[-1][2] == [{"row": 4, "expect": {"B": "AEE/ORD/2", "H": "AE3", "L": "7", "K": "7"},
                                   "set": {"L": 2.0, "K": 2.0}}]
    assert (line(data, 4)["quoted_qty"], line(data, 4)["ordered_qty"]) == (2, 2)
    # an added item: K = L in the copy too
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "add": [{"sku": "AE1", "qty": 4, "unit_price": 9}]},
                  ADMIN, TODAY)
    assert line(data, 5)["quoted_qty"] == 4


def line(db, row):
    return db.execute("SELECT * FROM order_log_lines WHERE sheet_row = %s", (row,)).fetchone()


def test_order_for_edit(data):
    o = se.order_for_edit(data, "aee/ord/1", STAFF, TODAY)
    assert o["order_number"] == "AEE/ORD/1" and not o["can_edit"] and "today or yesterday" in o["why_not"]
    assert [(x["row"], x["sku"], x["qty"], x["sent"]) for x in o["lines"]] == [(2, "AE1", 10, 5), (3, "AE2", 2, 2)]
    assert not o["can_change_sku"] and se.order_for_edit(data, "AEE/ORD/1", ADMIN, TODAY)["can_edit"]
    with pytest.raises(se.EditError) as e:
        se.order_for_edit(data, "AEE/ORD/999", ADMIN, TODAY)
    assert e.value.status_code == 404


def test_staff_only_recent_orders(data):
    sheet = FakeSheet()
    body = {"request_id": rid(), "lines": [{"row": 4, "qty": 3}]}
    with pytest.raises(se.EditError) as e:
        se.edit_order(data, sheet, "AEE/ORD/2", body, STAFF, TODAY)
    assert e.value.status_code == 403 and not sheet.calls
    assert se.edit_order(data, sheet, "AEE/ORD/2", body, STAFF, ON_21)["cells"] == 1
    with pytest.raises(se.EditError):    # accounts never change orders
        se.edit_order(data, sheet, "AEE/ORD/2", {**body, "request_id": rid()}, {**STAFF, "role": "accounts"}, ON_21)


def test_change_qty_and_price(data):
    sheet = FakeSheet()
    r = rid()
    out = se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r, "lines": [
        {"row": 4, "qty": 3, "unit_price": 12.5, "sku": "AE3", "description": "Thing"}]}, ADMIN, TODAY)
    assert out == {"status": "ok", "cells": 2, "added": 0}
    (kind, sent_rid, rows), = sheet.calls
    assert sent_rid == r and rows == [{"row": 4, "expect": {"B": "AEE/ORD/2", "H": "AE3", "L": "1", "M": "10"},
                                       "set": {"L": 3.0, "M": 12.5}}]
    ln = line(data, 4)
    assert ln["ordered_qty"] == 3 and ln["unit_price"] == 12.5          # the copy shows it right away
    h = se.history(data, ref="AEE/ORD/2")
    assert {(x["field"], x["old"], x["new"], x["status"], x["username"]) for x in h} == {
        ("qty", "1", "3", "written", "boss"), ("unit_price", "10", "12.5", "written", "boss")}
    # the same Save again (answer lost on the way back): nothing is sent twice
    assert se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r, "lines": [{"row": 4, "qty": 9}]}, ADMIN, TODAY)["already"]
    assert len(sheet.calls) == 1
    with pytest.raises(se.EditError, match="Nothing changed"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "qty": 3}]}, ADMIN, TODAY)


def test_qty_checks(data):
    sheet = FakeSheet()
    for it, msg in (({"row": 2, "qty": 4}, "5 were already sent"), ({"row": 2, "qty": 0}, "more than 0"),
                    ({"row": 2, "unit_price": -1}, "0 or more"), ({"row": 4, "qty": 2}, "not an item of order"),
                    ({"row": 2, "cancel": True}, "Change the quantity to 5")):
        with pytest.raises(se.EditError, match=msg):
            se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": rid(), "lines": [it]}, ADMIN, TODAY)
    assert not sheet.calls


def test_client_and_po_change_every_row(data):
    sheet = FakeSheet()
    se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": rid(), "customer": "BIG CUSTOMER  PVT LTD", "po_number": "PO-77"},
                  ADMIN, TODAY)
    (_, _, rows), = sheet.calls
    assert [(r["row"], r["expect"]["D"], r["set"]) for r in rows] == [
        (2, "BIG CUSTOMER LTD", {"D": "BIG CUSTOMER PVT LTD"}), (3, "BIG CUSTOMER LTD", {"D": "BIG CUSTOMER PVT LTD"})]
    with pytest.raises(se.EditError, match="blank"):
        se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": rid(), "customer": "  "}, ADMIN, TODAY)


def test_new_client_must_be_in_the_client_list(data):
    """As in Punch Order: a changed client must be one of the list (spelling taken from the list); an order whose old
    client is not in the list can still get other changes."""
    from app import orders
    orders.clear_client_cache()

    class ClientSheet(FakeSheet):
        def clients(self):
            return ["BIG CUSTOMER PVT LTD", "OTHER CO"]
    sheet = ClientSheet()
    try:
        with pytest.raises(se.EditError, match="not in the client list"):
            se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": rid(), "customer": "BIG CUSTMER PVT LTD"}, ADMIN, TODAY)
        assert not sheet.calls
        se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": rid(), "customer": "big customer pvt. ltd"}, ADMIN, TODAY)
        (_, _, rows), = sheet.calls
        assert {r["set"]["D"] for r in rows} == {"BIG CUSTOMER PVT LTD"}               # the list's spelling
        sheet2 = ClientSheet()                                                          # old client not in the list:
        se.edit_order(data, sheet2, "AEE/ORD/1", {"request_id": rid(), "customer": "BIG CUSTOMER PVT LTD",
                                                  "po_number": "PO-88"}, ADMIN, TODAY)  # unchanged client is fine
        assert sheet2.calls
    finally:
        orders.clear_client_cache()


def test_sku_change_admin_only(data):
    sheet = FakeSheet()
    with pytest.raises(se.EditError) as e:
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "sku": "AE2"}]}, STAFF, ON_21)
    assert e.value.status_code == 403
    with pytest.raises(se.EditError, match="not in the ITEM LIST"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "sku": "X"}]}, ADMIN, TODAY)
    with pytest.raises(se.EditError, match="already sent with this SKU"):
        se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": rid(), "lines": [{"row": 2, "sku": "AE3"}]}, ADMIN, TODAY)
    with pytest.raises(se.EditError, match="Write why in the Note box: the SKU changes"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "sku": "ae2"}]}, ADMIN, TODAY)
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "sku": "ae2"}],
                                             "note": "client wants the other make"}, ADMIN, TODAY)
    (_, _, rows), = sheet.calls
    assert rows[0]["expect"]["H"] == "AE3" and rows[0]["set"] == {"H": "AE2", "I": "P-AE2"}   # part no. from the ITEM LIST
    assert line(data, 4)["sku"] == "AE2"


def test_cancel_closes_the_item_everywhere(data):
    sheet = FakeSheet()
    with pytest.raises(se.EditError, match="Choose why"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "cancel": True}]}, STAFF, ON_21)
    with pytest.raises(se.EditError, match="Other"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "cancel": True,
                                                                                "cancel_reason": "other"}]}, STAFF, ON_21)
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "cancel": True, "cancel_reason": "item_removed",
                                                                            "cancel_note": "by phone"}]}, STAFF, ON_21)
    (_, _, rows), = sheet.calls
    want = "CANCELLED by ramesh on 21/11/2026 · Client removed this item · by phone"
    assert rows[0]["expect"]["O"] == "" and rows[0]["set"] == {"O": want}
    assert line(data, 4)["status"] == want
    assert [x["note"] for x in se.history(data, ref="AEE/ORD/2")] == ["Cancelled: Client removed this item · by phone"]
    o = next(o for o in d.pending_orders(data, TODAY) if o["order_number"] == "AEE/ORD/2")
    assert o["can"] == "closed" and o["lines"][0]["cancelled"] and o["lines"][0]["closed_note"].startswith("Cancelled")
    card = next(c for c in d.orders_board(data)["orders"] if c["order_number"] == "AEE/ORD/2")
    assert (card["cancelled_items"], card["closed_items"], card["sent_items"], card["lines"]) == (1, 0, 0, [])
    from app.picklist_save import _check
    with pytest.raises(d.DashboardError, match="cancelled"):
        _check(data, {"order_number": "AEE/ORD/2", "items": [{"sku": "AE3", "qty": 1, "row": 4}]}, TODAY)
    from app.local_purchase import add_requests
    with pytest.raises(d.DashboardError, match="cancelled"):
        add_requests(data, "AEE/ORD/2", [{"sku": "AE3", "qty": 1}])
    # a cancelled item is changed only after opening it again
    with pytest.raises(se.EditError, match="open it again"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "qty": 2}]}, ADMIN, TODAY)
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "cancel": False, "qty": 2}]}, ADMIN, TODAY)
    assert sheet.calls[-1][2][0]["set"] == {"O": "", "L": 2.0} and line(data, 4)["status"] == ""


def test_cancelled_line_takes_no_out_rows(db):
    from tests.test_dashboard import MH, m
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
               "VALUES ('P-AE1', 'PAE1', 'AE1', 'x', '{}', 'x')")
    db.commit()
    d.sync_moves(db, manual=[MH, m("AE1", "Out", "06/11/2026", "2", "A", "BY MAIL")], imported=IMPORT)
    head = OL_HEAD + ["Status"]
    d.sync_order_log(db, answer={"header": head, "first_row": 2, "rows": [
        ol("AEE/ORD/1", "2026-11-01", "A", "PO-1", "AE1", 2) + ["CANCELLED by x on 02/11/2026"],
        ol("AEE/ORD/2", "2026-11-02", "A", "PO-2", "AE1", 2) + [""]]})
    lines = {ln["order_number"]: ln for ln in d._order_lines(db)}
    assert lines["AEE/ORD/1"]["cancelled"] and lines["AEE/ORD/1"]["sent"] == 0
    assert lines["AEE/ORD/2"]["sent"] == 2      # the Out went to the real order, not the cancelled one


def test_sheet_changed_meanwhile(data):
    sheet = FakeSheet({"status": "changed", "mismatches": ['row 4 column L: the sheet has "7", expected "1"']})
    with pytest.raises(se.EditError) as e:
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "qty": 3}]}, ADMIN, TODAY)
    assert e.value.status_code == 409 and e.value.extra["code"] == "changed" and "Nothing was saved" in str(e.value)
    assert line(data, 4)["ordered_qty"] == 1
    h, = se.history(data, ref="AEE/ORD/2")
    assert h["status"] == "changed" and "expected" in h["reason"] and not h["can_undo"]


def test_no_answer_then_retry(data):
    sheet = FakeSheet(OrderSheetNoAnswer("timed out"))
    r = rid()
    body = {"request_id": r, "lines": [{"row": 4, "qty": 3}]}
    with pytest.raises(se.EditError) as e:
        se.edit_order(data, sheet, "AEE/ORD/2", body, ADMIN, TODAY)
    assert e.value.status_code == 503 and e.value.extra["code"] == "no_answer"
    assert se.history(data)[0]["status"] == "unknown"
    se.edit_order(data, sheet, "AEE/ORD/2", body, ADMIN, TODAY)      # Save again: same request_id
    assert sheet.calls[0][1] == sheet.calls[1][1] == r
    assert [x["status"] for x in se.history(data)] == ["written", "failed"]
    # a refusal: failed, nothing in the copy
    sheet = FakeSheet(OrderSheetError("The sheet refused the change"))
    with pytest.raises(se.EditError, match="Not saved"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "qty": 8}]}, ADMIN, TODAY)
    assert line(data, 4)["ordered_qty"] == 3


def test_lost_answer_seen_in_the_sheet(data):
    """The first try was written, its answer lost, and the sheet was read since: Save again = already done."""
    r = rid()
    with pytest.raises(se.EditError):
        se.edit_order(data, FakeSheet(OrderSheetNoAnswer("timed out")), "AEE/ORD/2",
                      {"request_id": r, "lines": [{"row": 4, "qty": 3}]}, ADMIN, TODAY)
    data.execute("UPDATE order_log_lines SET ordered_qty = 3 WHERE sheet_row = 4")   # the next read shows it
    data.commit()
    sheet = FakeSheet()
    assert se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r, "lines": [{"row": 4, "qty": 3}]}, ADMIN, TODAY)["already"]
    assert not sheet.calls and se.history(data)[0]["status"] == "written"


def test_add_items(data):
    sheet = FakeSheet()
    r = rid()
    out = se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r, "lines": [{"row": 4, "qty": 2}],
                                                  "add": [{"sku": "ae1", "qty": 4, "unit_price": 99}]}, ADMIN, TODAY)
    assert out == {"status": "ok", "cells": 1, "added": 1}
    add = sheet.calls[1]
    assert add[0] == "add" and add[1] == str(uuid.uuid5(uuid.UUID(r), "add")) and add[2:4] == ("AEE/ORD/2", 4)
    assert add[4] == [{"sku": "AE1", "part_no": "P-AE1", "description": "Thing", "make": "", "quoted_qty": 4.0,
                       "received_qty": 4.0, "unit_price": 99.0}]
    new = line(data, 5)
    assert (new["order_number"], new["sku"], new["ordered_qty"], new["customer"], new["po_number"]) == \
        ("AEE/ORD/2", "AE1", 4, "OTHER CO", "4500123")
    added = [x for x in se.history(data, ref="AEE/ORD/2") if x["field"] == "added"]
    assert added[0]["row"] == 5 and added[0]["new"] == "AE1 x 4 @ 99" and added[0]["can_undo"]
    with pytest.raises(se.EditError, match="not in the ITEM LIST"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "add": [{"sku": "X", "qty": 1}]}, ADMIN, TODAY)
    # the changes were written but the new items were refused: said so
    sheet = FakeSheet({"status": "ok", "cells": 1}, OrderSheetError("busy"))
    with pytest.raises(se.EditError, match="changes were saved, but the new items were NOT added"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "qty": 3}],
                                                "add": [{"sku": "AE2", "qty": 1}]}, ADMIN, TODAY)
    # the changes were written, the new items' answer was lost: Save again sends ONLY the items (same ids)
    r = rid()
    body = {"request_id": r, "lines": [{"row": 4, "qty": 5}], "add": [{"sku": "AE2", "qty": 1}]}
    sheet = FakeSheet({"status": "ok", "cells": 1}, OrderSheetNoAnswer("timed out"), {"status": "ok", "first_row": 7, "rows": 1})
    with pytest.raises(se.EditError) as e:
        se.edit_order(data, sheet, "AEE/ORD/2", body, ADMIN, TODAY)
    assert e.value.status_code == 503
    assert se.edit_order(data, sheet, "AEE/ORD/2", body, ADMIN, TODAY) == {"status": "ok", "cells": 0, "added": 1}
    assert [c[0] for c in sheet.calls] == ["edit", "add", "add"] and sheet.calls[1][1] == sheet.calls[2][1]
    assert line(data, 7)["sku"] == "AE2"
    assert se.edit_order(data, sheet, "AEE/ORD/2", body, ADMIN, TODAY)["already"] and len(sheet.calls) == 3


def test_undo(data):
    sheet = FakeSheet()
    r = rid()
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r, "lines": [{"row": 4, "qty": 3, "cancel": None}]}, STAFF, ON_21)
    with pytest.raises(se.EditError) as e:       # someone else's change: admin only
        se.undo(data, r, STAFF2, lambda: sheet, None, ON_21)
    assert e.value.status_code == 403
    with pytest.raises(se.EditError):            # own change, but the order is not recent any more
        se.undo(data, r, STAFF, lambda: sheet, None, TODAY)
    assert se.undo(data, r, STAFF, lambda: sheet, None, ON_21)["cells"] == 1
    assert sheet.calls[-1][2] == [{"row": 4, "expect": {"B": "AEE/ORD/2", "H": "AE3", "L": "3"}, "set": {"L": 1.0}}]
    assert line(data, 4)["ordered_qty"] == 1
    h = se.history(data, ref="AEE/ORD/2")
    assert h[0]["undo_of"] == h[1]["id"] and h[1]["undone_by"] == h[0]["id"] and not h[1]["can_undo"]
    with pytest.raises(se.EditError, match="Nothing to undo"):
        se.undo(data, r, ADMIN, lambda: sheet, None, TODAY)
    # an undo after a SKU change checks the NEW SKU in column H
    r2 = rid()
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r2, "lines": [{"row": 4, "sku": "AE2"}], "note": "x"}, ADMIN, TODAY)
    se.undo(data, r2, ADMIN, lambda: sheet, None, TODAY)
    assert sheet.calls[-1][2][0]["expect"]["H"] == "AE2" and sheet.calls[-1][2][0]["set"] == {"H": "AE3", "I": "P-AE3"}
    assert line(data, 4)["sku"] == "AE3"


def test_fill_invoice(data):
    assert any(g["party"] == "TAYAL BROTHERS" for g in d.invoice_needed(data))
    sheet = FakeSheet()
    out = se.fill_invoice(data, sheet, {"request_id": rid(), "rows": [4, 5], "invoice_no": " TB/55 "}, STAFF)
    assert out == {"status": "ok", "rows": 2}
    (_, _, tab, rows), = sheet.calls
    assert tab == "In/Out (Manual)1" and rows == [
        {"row": 4, "expect": {"B": "AE1", "J": "", "K": "TAYAL BROTHERS", "L": ""}, "set": {"J": "TB/55"}},
        {"row": 5, "expect": {"B": "AE2", "J": "", "K": "TAYAL BROTHERS", "L": ""}, "set": {"J": "TB/55"}}]
    assert not any(g["party"] == "TAYAL BROTHERS" for g in d.invoice_needed(data))      # the copy shows it right away
    h = se.history(data)
    assert {(x["tab"], x["row"], x["old"], x["new"], x["label"]) for x in h} == {
        ("In/Out (Manual)1", 4, "", "TB/55", "Invoice no."), ("In/Out (Manual)1", 5, "", "TB/55", "Invoice no.")}
    # undo puts the blank back
    se.undo(data, h[0]["request_id"], STAFF, None, lambda: sheet)
    assert sheet.calls[-1][3][0] == {"row": 4, "expect": {"B": "AE1", "J": "TB/55"}, "set": {"J": ""}}
    assert any(g["party"] == "TAYAL BROTHERS" for g in d.invoice_needed(data))


def test_fill_invoice_checks(data):
    sheet = FakeSheet()
    for rows, inv, msg in (([6], "NEED INVOICE", "Type the invoice number"), ([7], "X/1", "already has an invoice"),
                           ([4, 6], "X/1", "not one purchase"), ([11], "X/1", "not a purchase")):
        with pytest.raises(se.EditError, match=msg):
            se.fill_invoice(data, sheet, {"request_id": rid(), "rows": rows, "invoice_no": inv}, STAFF)
    # the same supplier's invoice already in In/Out: asked first
    body = {"request_id": rid(), "rows": [6], "invoice_no": "amh/26-27/77"}
    with pytest.raises(se.EditError) as e:
        se.fill_invoice(data, sheet, body, STAFF)
    assert e.value.status_code == 409 and e.value.extra == {"code": "duplicate_invoice", "rows": [7]}
    assert not sheet.calls
    se.fill_invoice(data, sheet, {**body, "confirm_duplicate": True}, {**STAFF, "role": "accounts"})
    assert sheet.calls[0][3][0]["expect"]["J"] == "NEED INVOICE"
    sheet = FakeSheet(LocalPurchaseSheetNoAnswer("timed out"))
    with pytest.raises(se.EditError) as e:
        se.fill_invoice(data, sheet, {"request_id": rid(), "rows": [4, 5], "invoice_no": "TB/1"}, STAFF)
    assert e.value.status_code == 503


def _api(data, monkeypatch, sheet, lp=None):
    from contextlib import contextmanager

    import app.local_purchase_sheet as lps
    import app.order_sheet as osh
    from app import api, auth_web

    @contextmanager
    def conn():
        yield data
    monkeypatch.setattr(api, "connect", conn)
    monkeypatch.setattr(auth_web, "_connect", conn)
    monkeypatch.setattr(osh, "get_order_sheet", lambda: sheet)
    monkeypatch.setattr(lps, "get_local_purchase_sheet", lambda: lp or FakeSheet())
    monkeypatch.setattr(api, "_refresh_order_log", lambda: None)
    monkeypatch.setattr(api, "_refresh_after_save", lambda: None)
    return api


def test_api(data, monkeypatch):
    from fastapi.testclient import TestClient
    sheet = FakeSheet({"status": "changed", "mismatches": ["row 4 column L"]})
    api = _api(data, monkeypatch, sheet)
    synced = []
    monkeypatch.setattr(api, "_sync_order_log", lambda conn: synced.append(1))
    c = TestClient(api.app)
    r = c.get("/orders/edit", params={"order": "AEE/ORD/2"})
    assert r.status_code == 200 and r.json()["can_edit"] and r.json()["lines"][0]["row"] == 4
    body = {"order_number": "AEE/ORD/2", "request_id": rid(), "lines": [{"row": 4, "qty": 3}]}
    r = c.post("/orders/edit", json=body)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "changed" and synced == [1]
    r = c.post("/orders/edit", json={**body, "request_id": rid()})
    assert r.status_code == 200 and r.json()["cells"] == 1
    r = c.get("/edits", params={"q": "ORD/2"})
    assert [e["status"] for e in r.json()["edits"]] == ["written", "changed"]
    assert c.post("/edits/undo", json={"request_id": r.json()["edits"][0]["request_id"]}).status_code == 200


def test_api_logged_in(data, monkeypatch):
    """With login on: the user's name goes in the log; Accounts may type an invoice no. but not change orders."""
    from fastapi.testclient import TestClient

    from tests.test_accounts import _login
    monkeypatch.setenv("AUTH_REQUIRED", "on")
    lp = FakeSheet()
    api = _api(data, monkeypatch, FakeSheet(), lp)
    acc = TestClient(api.app)
    _login(data, acc, "zz.acc", "accounts")
    assert acc.get("/orders/edit", params={"order": "AEE/ORD/2"}).status_code == 403
    r = acc.post("/edits/purchase-invoice", json={"request_id": rid(), "rows": [4, 5], "invoice_no": "TB/55"})
    assert r.status_code == 200 and len(lp.calls) == 1
    assert {e["username"] for e in se.history(data)} == {"zz.acc"}
    staff = TestClient(api.app)
    _login(data, staff, "zz.staff", "staff")
    r = staff.get("/orders/edit", params={"order": "AEE/ORD/2"})
    assert r.status_code == 200 and not r.json()["can_edit"]       # dated 20/11: staff can't change it now
    r = staff.post("/orders/edit", json={"order_number": "AEE/ORD/2", "request_id": rid(), "lines": [{"row": 4, "qty": 3}]})
    assert r.status_code == 403 and "today or yesterday" in r.json()["detail"]


def test_fill_price(data):
    """A purchase punched at ₹0 (price not known then): the price is typed later into column N of those In rows,
    logged, and can be undone. Only rows still at 0 / blank, only real purchases."""
    sheet = FakeSheet()
    assert data.execute("SELECT unit_price FROM stock_moves WHERE source = 'manual' AND sheet_row = 6").fetchone()["unit_price"] is None
    out = se.fill_price(data, sheet, {"request_id": rid(), "prices": [{"row": 6, "unit_price": "3,500"}]}, STAFF)
    assert out == {"status": "ok", "rows": 1}
    (_, _, tab, rows), = sheet.calls
    assert tab == "In/Out (Manual)1" and rows == [
        {"row": 6, "expect": {"B": "AE3", "K": "ANAND MOTOR HOUSE", "N": ""}, "set": {"N": 3500.0}}]
    assert data.execute("SELECT unit_price FROM stock_moves WHERE source = 'manual' AND sheet_row = 6").fetchone()["unit_price"] == 3500
    h = se.history(data)
    assert [(x["row"], x["old"], x["new"], x["label"]) for x in h] == [(6, "", "3500", "Purchase price")]
    se.undo(data, h[0]["request_id"], STAFF, None, lambda: sheet)
    assert sheet.calls[-1][3][0] == {"row": 6, "expect": {"B": "AE3", "N": "3500"}, "set": {"N": ""}}
    assert data.execute("SELECT unit_price FROM stock_moves WHERE source = 'manual' AND sheet_row = 6").fetchone()["unit_price"] is None


def test_fill_price_checks(data):
    sheet = FakeSheet()
    for prices, msg in (([{"row": 4, "unit_price": 120}], "already has a price"),          # TAYAL: priced at 100
                        ([{"row": 6, "unit_price": 0}], "more than 0"), ([{"row": 6, "unit_price": "abc"}], "not a number"),
                        ([{"row": 6, "unit_price": 1}, {"row": 7, "unit_price": 1}], "not one purchase"),
                        ([{"row": 10, "unit_price": 5}], "not a purchase"),               # OLD STOCK
                        ([{"row": 9, "unit_price": 5}], "not a purchase"),                # a customer's RETURN
                        ([{"row": 6, "unit_price": 1}, {"row": 6, "unit_price": 2}], "twice"), ([], "at least one")):
        with pytest.raises(se.EditError, match=msg):
            se.fill_price(data, sheet, {"request_id": rid(), "prices": prices}, STAFF)
    assert not sheet.calls
    sheet = FakeSheet(LocalPurchaseSheetNoAnswer("timed out"))
    with pytest.raises(se.EditError) as e:
        se.fill_price(data, sheet, {"request_id": rid(), "prices": [{"row": 8, "unit_price": 99}]}, {**STAFF, "role": "accounts"})
    assert e.value.status_code == 503


def test_rate_down_needs_a_note(data):
    sheet = FakeSheet()
    with pytest.raises(se.EditError, match="a rate goes down"):
        se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "unit_price": 8}]}, ADMIN, TODAY)
    assert not sheet.calls
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "unit_price": 8}],
                                             "note": "client got the old rate"}, ADMIN, TODAY)
    assert [x["note"] for x in se.history(data, ref="AEE/ORD/2")] == ["client got the old rate"]
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": rid(), "lines": [{"row": 4, "unit_price": 9}]}, ADMIN, TODAY)  # up: no note


def test_cancel_whole_order(data):
    """AEE/ORD/1: AE1 5 of 10 sent, AE2 fully sent. AEE/ORD/2: nothing sent."""
    sheet = FakeSheet()
    with pytest.raises(se.EditError, match="Choose why"):
        se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": rid(), "cancel_order": {"reason": "item_removed"}}, ADMIN, TODAY)
    with pytest.raises(se.EditError, match="on its own"):
        se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": rid(), "cancel_order": {"reason": "mistake"},
                                                 "lines": [{"row": 3, "qty": 2}]}, ADMIN, TODAY)
    # partly sent: what was sent stays (qty = sent), the fully sent item is kept, nothing deleted
    r = rid()
    out = se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": r, "cancel_order": {"reason": "client_cancelled", "note": "mail 5/12"}},
                        ADMIN, TODAY)
    assert out["cancel_order"] == {"cancelled": [], "reduced": ["AE1 (5 of 10 sent)"], "kept": ["AE2"]}
    assert sheet.calls[-1][2] == [{"row": 2, "expect": {"B": "AEE/ORD/1", "H": "AE1", "L": "10"}, "set": {"L": 5.0}}]
    assert line(data, 2)["ordered_qty"] == 5
    assert se.history(data, ref="AEE/ORD/1")[0]["note"] == "Whole order cancelled: Client cancelled the PO · mail 5/12"
    with pytest.raises(se.EditError, match="Nothing left to cancel"):
        se.edit_order(data, sheet, "AEE/ORD/1", {"request_id": rid(), "cancel_order": {"reason": "mistake"}}, ADMIN, TODAY)
    se.undo(data, r, ADMIN, lambda: sheet, None, TODAY)              # Undo: the qty back
    assert line(data, 2)["ordered_qty"] == 10
    # nothing sent: every item cancelled -> hidden from the order lists unless asked for
    r2 = rid()
    out = se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r2, "cancel_order": {"reason": "mistake"}}, ADMIN, TODAY)
    assert out["cancel_order"]["cancelled"] == ["AE3"]
    assert line(data, 4)["status"] == "CANCELLED by boss on 26/11/2026 · Punched by mistake / punched twice"
    nums = lambda **kw: {o["order_number"]: o for o in d.picklist_orders(data, **kw)}  # noqa: E731
    assert "AEE/ORD/2" not in nums() and nums(state="cancelled")["AEE/ORD/2"]["cancel_reason"] == "Punched by mistake / punched twice"
    assert "AEE/ORD/1" in nums()
    card = next(c for c in d.orders_board(data)["orders"] if c["order_number"] == "AEE/ORD/2")
    assert card["state"] == "cancelled" and card["cancel_reason"] == "Punched by mistake / punched twice"
    from app.edit_story import actions
    assert actions(data)["actions"][0]["title"] == "cancelled the whole order AEE/ORD/2"
    se.undo(data, r2, ADMIN, lambda: sheet, None, TODAY)             # Undo brings the order back
    assert line(data, 4)["status"] == "" and "AEE/ORD/2" in nums()


def test_undo_an_added_item_cancels_its_row(data):
    sheet = FakeSheet()
    r = rid()
    se.edit_order(data, sheet, "AEE/ORD/2", {"request_id": r, "add": [{"sku": "AE1", "qty": 4, "unit_price": 99}]}, ADMIN, TODAY)
    arid = str(uuid.uuid5(uuid.UUID(r), "add"))
    out = se.undo(data, arid, ADMIN, lambda: sheet, None, TODAY)
    assert out["cells"] == 1
    assert sheet.calls[-1][2] == [{"row": 5, "expect": {"B": "AEE/ORD/2", "H": "AE1", "O": ""},
                                   "set": {"O": "CANCELLED by boss on 26/11/2026 · Undo of an item added by mistake"}}]
    assert line(data, 5)["status"].startswith("CANCELLED") and line(data, 5)["ordered_qty"] == 4   # the row stays
    with pytest.raises(se.EditError, match="Nothing to undo"):
        se.undo(data, arid, ADMIN, lambda: sheet, None, TODAY)
    from app.edit_story import actions
    took = next(a for a in actions(data)["actions"] if a["undo"])
    assert took["title"] == "took back the item added to order AEE/ORD/2 by mistake" and not took["can_undo"]
