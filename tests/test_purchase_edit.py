"""Edit / Delete a local purchase (the user's decisions of 2026-12-09), through a fake Local Purchase script.

The test data (tests/test_dashboard.py), In/Out (Manual)1:
  row 4  AE1 In 20/11/2026 qty 5 @100  TAYAL BROTHERS (no invoice no.)    } one purchase
  row 5  AE2 In 20/11/2026 qty 2 @50   TAYAL BROTHERS                     }
  row 6  AE3 In 21/11/2026 qty 4       ANAND MOTOR HOUSE, J = NEED INVOICE
  row 7  AE3 In 10/11/2026 qty 4       ANAND MOTOR HOUSE, J = AMH/26-27/77
  row 8  AE3 In 11/11/2026 qty 4       SUPREME, L = SUP/9
Stock (IMS tab): AE1 4, AE2 0, AE3 30.
"""
import uuid
from datetime import date

import pytest

from app import accounts
from app import purchase_edit as pe
from app import sheet_edit as se
from app.edit_story import actions
from app.local_purchase_sheet import LocalPurchaseSheetNoAnswer
from tests.test_dashboard import data  # noqa: F401  (the fixture)

ADMIN = {"username": "boss", "full_name": "Boss", "role": "admin"}
STAFF = {"username": "ramesh", "full_name": "Ramesh", "role": "staff"}
ACCOUNTS = {"username": "acc", "full_name": "Acc", "role": "accounts"}
TODAY = date(2026, 12, 9)


class FakeLP:
    def __init__(self, *answers):
        self.edits, self.deletes, self.answers = [], [], list(answers)

    def _answer(self, default):
        if self.answers:
            a = self.answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        return default

    def edit(self, rid, tab, rows):
        self.edits.append((rid, tab, rows))
        return self._answer({"status": "ok", "cells": sum(len(r["set"]) for r in rows)})

    def delete_rows(self, rid, rows, check_only=False):
        self.deletes.append((rid, rows))
        return self._answer({"status": "ok", "rows": len(rows)})


def rid():
    return str(uuid.uuid4())


@pytest.fixture(autouse=True)
def _accounts_from_november(monkeypatch):
    monkeypatch.setattr(accounts, "start_date", lambda today=None: date(2026, 11, 1))


def tayal(db):
    p = pe.preview(db, [4], ADMIN)
    return p, {"party": p["party"], "invoice": p["invoice"], "date_text": p["date_text"],
               "items": [{"row": i["row"], "sku": i["sku"], "qty": i["qty"], "unit_price": i["unit_price"]} for i in p["items"]]}


def body_edit(p, was, **change):
    b = {"request_id": rid(), "shown": [i["row"] for i in p["items"]], "was": was, "party": p["party"],
         "invoice_no": p["invoice"], "date": p["date"],
         "items": [{"row": i["row"], "sku": i["sku"], "qty": i["qty"], "unit_price": i["unit_price"]} for i in p["items"]]}
    b.update(change)
    return b


def move(db, row):
    return db.execute("SELECT * FROM stock_moves WHERE source = 'manual' AND sheet_row = %s", (row,)).fetchone()


def test_preview_is_the_whole_purchase(data):
    p, _ = tayal(data)
    assert (p["party"], p["invoice"], p["date"], p["date_text"]) == ("TAYAL BROTHERS", "", "2026-11-20", "20/11/2026")
    assert [(i["row"], i["sku"], i["qty"], i["unit_price"]) for i in p["items"]] == [(4, "AE1", 5, 100), (5, "AE2", 2, 50)]
    assert p["stock"] == {"AE1": 4, "AE2": 0} and p["can_change"] and p["tally"] is None
    assert pe.preview(data, [5], STAFF)["items"] == p["items"]          # any row of it: the whole purchase
    assert not pe.preview(data, [4], ACCOUNTS)["can_change"]
    with pytest.raises(se.EditError):
        pe.preview(data, [11], ADMIN)                                   # an Out row is not a purchase
    with pytest.raises(se.EditError):
        pe.preview(data, [4, 6], ADMIN)                                 # two purchases


def test_edit_writes_only_what_changed_and_undo(data):
    p, was = tayal(data)
    lp = FakeLP()
    b = body_edit(p, was, party="Tayal Brothers Pvt", invoice_no="TB/12/26-27", date="2026-11-21",
                  items=[{"row": 4, "sku": "AE1", "qty": 4, "unit_price": 100}, {"row": 5, "sku": "ae3", "qty": 2, "unit_price": 55}],
                  note="bill came")
    out = pe.edit(data, lp, b, STAFF, TODAY)
    assert out == {"status": "ok", "cells": 9, "rows": 2}
    (_, tab, rows), = lp.edits
    assert tab == "In/Out (Manual)1"
    assert rows[0] == {"row": 4, "expect": {"B": "AE1", "D": "20/11/2026", "E": "5", "K": "TAYAL BROTHERS", "J": ""},
                       "set": {"K": "Tayal Brothers Pvt", "J": "TB/12/26-27", "D": "2026-11-21", "E": 4.0}}
    assert rows[1] == {"row": 5, "expect": {"B": "AE2", "D": "20/11/2026", "E": "2", "K": "TAYAL BROTHERS", "J": "", "N": "50"},
                       "set": {"K": "Tayal Brothers Pvt", "J": "TB/12/26-27", "D": "2026-11-21", "B": "AE3", "N": 55.0}}
    m4, m5 = move(data, 4), move(data, 5)
    assert (m4["party"], m4["ref"], m4["move_date"], m4["date_text"], m4["qty"]) == (
        "Tayal Brothers Pvt", "TB/12/26-27", date(2026, 11, 21), "21/11/2026", 4)
    assert (m5["sku"], m5["unit_price"], m5["part_number"]) == ("AE3", 55, "P-AE3")
    card, = actions(data, kind="purchase")["actions"]
    assert card["title"] == "changed the purchase from Tayal Brothers Pvt" and card["kind"] == "purchase"
    assert card["lines"][:3] == ["Party: TAYAL BROTHERS → Tayal Brothers Pvt", "Invoice no.: blank → TB/12/26-27",
                                 "Date: 20/11/2026 → 21/11/2026"]
    assert "AE1 (row 4): Qty 5 → 4" in card["lines"] and "AE3 (row 5): SKU AE2 → AE3 · Price ₹50 → ₹55" in card["lines"]
    # the same Save again (a lost answer): nothing sent again
    assert pe.edit(data, lp, b, STAFF, TODAY)["already"] and len(lp.edits) == 1
    # Undo puts every cell back (checked against what was written)
    lp2 = FakeLP()
    se.undo(data, b["request_id"], STAFF, lambda: None, lambda: lp2, TODAY)
    (_, _, back), = lp2.edits
    assert back[0]["expect"]["E"] == "4" and back[0]["set"]["E"] == 5.0 and back[0]["set"]["D"] == "20/11/2026"
    assert back[1]["expect"]["B"] == "AE3" and back[1]["set"]["B"] == "AE2" and back[1]["set"]["N"] == 50.0
    m4, m5 = move(data, 4), move(data, 5)
    assert (m4["party"], m4["ref"], m4["date_text"], m4["move_date"], m4["qty"]) == ("TAYAL BROTHERS", "", "20/11/2026", date(2026, 11, 20), 5)
    assert (m5["sku"], m5["unit_price"]) == ("AE2", 50)


def test_edit_refuses_what_changed_meanwhile(data):
    p, was = tayal(data)
    stale = {**was, "items": [{**was["items"][0], "qty": 6}, was["items"][1]]}      # the page showed qty 6
    with pytest.raises(se.EditError) as e:
        pe.edit(data, FakeLP(), body_edit(p, stale, items=[{"row": 4, "sku": "AE1", "qty": 3, "unit_price": 100},
                                                           {"row": 5, "sku": "AE2", "qty": 2, "unit_price": 50}]), ADMIN, TODAY)
    assert e.value.status_code == 409 and e.value.extra["code"] == "changed" and "row 4" in str(e.value)
    with pytest.raises(se.EditError) as e:      # the page showed only one of the two rows
        pe.edit(data, FakeLP(), {**body_edit(p, was), "shown": [4]}, ADMIN, TODAY)
    assert e.value.extra["code"] == "changed"
    with pytest.raises(se.EditError) as e:
        pe.edit(data, FakeLP(), body_edit(p, was), ADMIN, TODAY)
    assert "Nothing was changed." in str(e.value)
    with pytest.raises(se.EditError) as e:
        pe.edit(data, FakeLP(), body_edit(p, was, items=[{"row": 4, "sku": "AE77", "qty": 5, "unit_price": 100},
                                                        {"row": 5, "sku": "AE2", "qty": 2, "unit_price": 50}]), ADMIN, TODAY)
    assert "AE77 is not in the item list" in str(e.value)
    with pytest.raises(se.EditError) as e:
        pe.edit(data, FakeLP(), body_edit(p, was, date="2026-12-10"), ADMIN, TODAY)
    assert "after today" in str(e.value)
    with pytest.raises(se.EditError) as e:
        pe.edit(data, FakeLP(), body_edit(p, was, party="OLD STOCK"), ADMIN, TODAY)
    assert "not a supplier" in str(e.value)
    with pytest.raises(se.EditError) as e:
        pe.edit(data, FakeLP(), body_edit(p, was, party="X"), ACCOUNTS, TODAY)
    assert e.value.status_code == 403
    assert not data.execute("SELECT 1 FROM sheet_edits").fetchone()


def test_invoice_column_and_duplicate(data):
    p = pe.preview(data, [6], ADMIN)                     # ANAND, J = NEED INVOICE
    was = {"party": p["party"], "invoice": p["invoice"], "date_text": p["date_text"],
           "items": [{"row": 6, "sku": "AE3", "qty": 4, "unit_price": None}]}
    b = body_edit(p, was, invoice_no="AMH/26-27/77")    # row 7 has it already
    with pytest.raises(se.EditError) as e:
        pe.edit(data, FakeLP(), b, ADMIN, TODAY)
    assert e.value.extra == {"code": "duplicate_invoice", "rows": [7]}
    lp = FakeLP()
    pe.edit(data, lp, {**b, "request_id": rid(), "confirm_duplicate": True}, ADMIN, TODAY)
    assert lp.edits[0][2][0]["set"] == {"J": "AMH/26-27/77"} and move(data, 6)["ref"] == "AMH/26-27/77"
    s = pe.preview(data, [8], ADMIN)                     # SUPREME: the invoice no. is in column L
    was = {"party": s["party"], "invoice": s["invoice"], "date_text": s["date_text"],
           "items": [{"row": 8, "sku": "AE3", "qty": 4, "unit_price": None}]}
    lp = FakeLP()
    pe.edit(data, lp, body_edit(s, was, invoice_no="SUP/10"), ADMIN, TODAY)
    assert lp.edits[0][2][0]["expect"]["L"] == "SUP/9" and lp.edits[0][2][0]["set"] == {"L": "SUP/10"}
    assert move(data, 8)["invoice_no"] == "SUP/10"


def test_marked_in_tally_is_blocked(data):
    key = next(g["key"] for g in accounts.entries(data, "purchase", "all")["rows"] if g["party"] == "TAYAL BROTHERS")
    accounts.mark(data, "purchase", key, "PV-12", "acc")
    p, was = tayal(data)
    assert not p["can_change"] and p["tally"]["voucher"] == "PV-12" and "Undo on the Accounts page" in p["why_not"]
    with pytest.raises(se.EditError) as e:
        pe.edit(data, FakeLP(), body_edit(p, was, party="X Y"), ADMIN, TODAY)
    assert e.value.extra["code"] == "tally"
    with pytest.raises(se.EditError) as e:
        pe.delete(data, FakeLP(), {"request_id": rid(), "shown": [4, 5], "was": was, "rows": [5], "reason": "twice"}, ADMIN)
    assert e.value.extra["code"] == "tally"
    assert not data.execute("SELECT 1 FROM sheet_edits").fetchone()


def test_delete_one_item(data):
    data.execute("""INSERT INTO local_purchase_entries (request_id, status, party, invoice_no, invoice_date, items, first_row, rows)
                    VALUES (%s, 'sent', 'TAYAL BROTHERS', 'NEED INVOICE', '2026-11-20',
                            '[{"sku": "AE1", "qty": 5, "unit_price": 100}, {"sku": "AE2", "qty": 2, "unit_price": 50}]', 4, 2)""",
                 (rid(),))
    data.execute("""INSERT INTO purchase_requests (order_number, sku, qty, status, bought_how, created_at)
                    VALUES ('AEE/ORD/9', 'AE1', 5, 'bought', 'auto', '2026-11-01')""")
    data.commit()
    p, was = tayal(data)
    before = [(r["sheet_row"], r["sku"]) for r in data.execute(
        "SELECT sheet_row, sku FROM stock_moves WHERE source = 'manual' ORDER BY sheet_row").fetchall()]
    lp = FakeLP()
    b = {"request_id": rid(), "shown": [4, 5], "was": was, "rows": [4], "reason": "twice", "note": "typed on the form too"}
    out = pe.delete(data, lp, b, STAFF)
    assert out == {"status": "ok", "rows": 1, "whole": False}
    assert lp.deletes == [(b["request_id"], [{"row": 4, "expect": {"B": "AE1", "C": "In", "D": "20/11/2026", "E": "5", "J": "",
                                                                   "K": "TAYAL BROTHERS"}}])]
    after = [(r["sheet_row"], r["sku"]) for r in data.execute(
        "SELECT sheet_row, sku FROM stock_moves WHERE source = 'manual' ORDER BY sheet_row").fetchall()]
    assert after == [(n - (1 if n > 4 else 0), s) for n, s in before if n != 4]
    e = data.execute("SELECT * FROM local_purchase_entries").fetchone()
    assert (e["first_row"], e["rows"], [i["sku"] for i in e["items"]], e["status"]) == (4, 1, ["AE2"], "sent")
    kept = data.execute("SELECT what, sheet_row, sku, reason FROM deleted_rows ORDER BY id").fetchall()
    assert [(k["what"], k["sheet_row"], k["sku"]) for k in kept] == [("In/Out (Manual)1", 4, "AE1"), ("local_purchase_entries", 4, "")]
    assert kept[0]["reason"] == "Purchase items deleted: Entered twice · typed on the form too"
    # the item marked received by that In row is open again (nothing else of AE1 came in since 01/11)
    assert data.execute("SELECT status FROM purchase_requests").fetchone()["status"] == "open"
    card, = actions(data, kind="purchase")["actions"]
    assert card["title"] == "deleted items of the purchase from TAYAL BROTHERS"
    assert card["lines"] == ["Deleted row 4: In AE1 × 5 on 20/11/2026 · TAYAL BROTHERS · invoice – · ₹100"]
    assert not actions(data, kind="order")["actions"]
    # the same Delete again (a lost answer): nothing sent again
    assert pe.delete(data, FakeLP(), b, STAFF)["already"]


def test_delete_whole_purchase_after_a_lost_answer(data):
    p, was = tayal(data)
    lp = FakeLP(LocalPurchaseSheetNoAnswer("timed out"))
    b = {"request_id": rid(), "shown": [4, 5], "was": was, "rows": [4, 5], "reason": "other", "note": "test entry"}
    with pytest.raises(se.EditError) as e:
        pe.delete(data, lp, b, ADMIN)
    assert e.value.extra["code"] == "no_answer" and "press Delete again" in str(e.value)
    assert move(data, 4)["sku"] == "AE1"                  # nothing known: the copy is not touched
    out = pe.delete(data, lp, b, ADMIN)                   # pressed again: the same request is sent again
    assert out["rows"] == 2 and out["whole"] and len(lp.deletes) == 2 and lp.deletes[0] == lp.deletes[1]
    assert move(data, 4)["sku"] == "AE3"                  # rows 6.. moved up by two
    card = actions(data, kind="purchase")["actions"][0]
    assert card["title"] == "deleted the purchase from TAYAL BROTHERS" and card["status"] == "saved"


def test_delete_needs_a_reason_and_staff(data):
    p, was = tayal(data)
    b = {"request_id": rid(), "shown": [4, 5], "was": was, "rows": [5], "reason": "", "note": ""}
    with pytest.raises(se.EditError):
        pe.delete(data, FakeLP(), b, ADMIN)
    with pytest.raises(se.EditError):
        pe.delete(data, FakeLP(), {**b, "reason": "other"}, ADMIN)
    with pytest.raises(se.EditError) as e:
        pe.delete(data, FakeLP(), {**b, "reason": "twice"}, ACCOUNTS)
    assert e.value.status_code == 403
    with pytest.raises(se.EditError) as e:
        pe.delete(data, FakeLP(), {**b, "reason": "twice", "rows": [7]}, ADMIN)
    assert "items of this purchase" in str(e.value)


# --------------------------------------------------------------------------- saved purchases with old row numbers
# The user's request of 2026-12-10 ("check for the bugs", production): rows deleted by hand in In/Out had moved the
# saved purchases' row numbers onto other purchases (e.g. JAI ENGINEERING's row 24133 = AESC's saved #52's old row).
# Edit / Delete must change only the saved purchase that really is the row: party + invoice (or NEED INVOICE + date)
# + SKU, never another supplier's or another bill's.
def saved(db, party, inv, day, items, first_row, rows):
    import json
    return db.execute("""INSERT INTO local_purchase_entries (request_id, status, party, invoice_no, invoice_date, items,
                                                             first_row, rows)
                         VALUES (%s, 'sent', %s, %s, %s, %s, %s, %s) RETURNING id""",
                      (rid(), party, inv, day, json.dumps(items), first_row, rows)).fetchone()["id"]


def entry(db, i):
    return db.execute("SELECT * FROM local_purchase_entries WHERE id = %s", (i,)).fetchone()


def stale(db):
    """TAYAL's own saved purchase now at rows 6-7 (its old numbers), SUPREME's old one at rows 4-5 (TAYAL's rows now)."""
    tay = saved(db, "TAYAL BROTHERS", "NEED INVOICE", "2026-11-20",
                [{"sku": "AE1", "qty": 5, "unit_price": 100}, {"sku": "AE2", "qty": 2, "unit_price": 50}], 6, 2)
    sup = saved(db, "SUPREME", "SUP/0", "2026-11-01",
                [{"sku": "AE1", "qty": 9, "unit_price": 7}, {"sku": "AE2", "qty": 9, "unit_price": 7}], 4, 2)
    db.commit()
    return tay, sup


def test_edit_changes_only_the_saved_purchase_that_is_the_row(data):
    tay, sup = stale(data)
    before = entry(data, sup)
    p, was = tayal(data)
    items = [{**i, "unit_price": 120} if i["row"] == 4 else i for i in body_edit(p, was)["items"]]
    pe.edit(data, FakeLP(), body_edit(p, was, items=items, invoice_no="TB/1"), STAFF, today=TODAY)
    t = entry(data, tay)
    assert [(i["sku"], i["unit_price"]) for i in t["items"]] == [("AE1", 120), ("AE2", 50)]
    assert t["invoice_no"] == "TB/1"
    s = entry(data, sup)                                   # the other supplier's saved purchase: untouched
    assert (s["items"], s["invoice_no"], s["party"], s["updated_at"]) == (before["items"], "SUP/0", "SUPREME",
                                                                          before["updated_at"])


def test_delete_changes_only_the_saved_purchase_that_is_the_row(data):
    tay, sup = stale(data)
    p, was = tayal(data)
    pe.delete(data, FakeLP(), {"request_id": rid(), "shown": [4, 5], "was": was, "rows": [4, 5], "reason": "twice"}, STAFF)
    assert entry(data, tay)["status"] == "cancelled"        # both its items went
    s = entry(data, sup)
    assert (s["status"], [i["sku"] for i in s["items"]]) == ("sent", ["AE1", "AE2"])
    assert [k["ref"] for k in data.execute(
        "SELECT ref FROM deleted_rows WHERE what = 'local_purchase_entries'").fetchall()] == ["TAYAL BROTHERS"]


def test_same_party_and_sku_of_another_bill_is_not_changed(data):
    # ANAND's bill AMH/26-27/77 (10/11) saved with an old row number that is now its NEED INVOICE purchase of 21/11
    # (row 6): the same party, the same SKU, but another bill -> not changed by editing / deleting row 6
    other = saved(data, "ANAND MOTOR HOUSE", "AMH/26-27/77", "2026-11-10", [{"sku": "AE3", "qty": 4, "unit_price": 0}], 6, 1)
    data.commit()
    p = pe.preview(data, [6], ADMIN)
    was = {"party": p["party"], "invoice": p["invoice"], "date_text": p["date_text"],
           "items": [{"row": i["row"], "sku": i["sku"], "qty": i["qty"], "unit_price": i["unit_price"]} for i in p["items"]]}
    items = [{**i, "unit_price": 55} for i in body_edit(p, was)["items"]]
    pe.edit(data, FakeLP(), body_edit(p, was, items=items), STAFF, today=TODAY)
    assert entry(data, other)["items"] == [{"sku": "AE3", "qty": 4, "unit_price": 0}]
    p = pe.preview(data, [6], ADMIN)
    was["items"][0]["unit_price"] = 55
    pe.delete(data, FakeLP(), {"request_id": rid(), "shown": [6], "was": was, "rows": [6], "reason": "twice"}, STAFF)
    assert entry(data, other)["status"] == "sent"


def test_saved_purchase_found_after_its_rows_moved(data):
    # SUPREME's SUP/9 (row 8 now) saved when it was row 2: found by party + invoice + SKU, follows the edit
    sid = saved(data, "SUPREME", "SUP/9", "2026-11-11", [{"sku": "AE3", "qty": 4, "unit_price": None}], 2, 1)
    data.commit()
    p = pe.preview(data, [8], ADMIN)
    was = {"party": p["party"], "invoice": p["invoice"], "date_text": p["date_text"],
           "items": [{"row": i["row"], "sku": i["sku"], "qty": i["qty"], "unit_price": i["unit_price"]} for i in p["items"]]}
    items = [{**i, "qty": 6} for i in body_edit(p, was)["items"]]
    pe.edit(data, FakeLP(), body_edit(p, was, items=items), STAFF, today=TODAY)
    assert [(i["sku"], i["qty"]) for i in entry(data, sid)["items"]] == [("AE3", 6)]
