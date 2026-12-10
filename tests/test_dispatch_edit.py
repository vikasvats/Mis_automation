"""Edit / Delete a dispatch (the user's decisions of 2026-12-09), through fake sheet scripts.

The test data (tests/test_dashboard.py), In/Out (Manual)1 Out rows:
  row 11 AE1 Out 05/11/2026 qty 3  Big Customer Pvt Ltd  PO-77    L AEE/1/26-27
  row 12 AE1 Out 06/11/2026 qty 2  BIG CUSTOMER LTD      BY MAIL  L AEE/2/26-27
  row 13 AE2 Out 01/10/2026 qty 9  BIG CUSTOMER LTD      BY MAIL  L AEE/0/26-27
  row 14 AE2 Out 15/11/2026 qty 1  BIG CUSTOMER LTD      BY MAIL  L AEE/3/26-27  } one dispatch (typed twice)
  row 18 AE2 Out 15/11/2026 qty 1  BIG CUSTOMER LTD      BY MAIL  L AEE/3/26-27  }
Order AEE/ORD/1 (01/11/2026, PO-77): AE1 x10 (rows 11 by PO + 12 by client), AE2 x2 (rows 14 + 18 by client).
Stock (IMS tab): AE1 4, AE2 0, AE3 30.
"""
from datetime import date

import pytest

from app import accounts
from app import dispatch_edit as de
from app import sheet_edit as se
from app.edit_story import actions
from app.picklist_sheet import KitSheetNoAnswer
from tests.test_dashboard import data  # noqa: F401  (the fixture)
from tests.test_purchase_edit import ACCOUNTS, ADMIN, STAFF, TODAY, FakeLP, move, rid


@pytest.fixture(autouse=True)
def _accounts_from_october(monkeypatch):
    monkeypatch.setattr(accounts, "start_date", lambda today=None: date(2026, 10, 15))


def look(db, row):
    p = de.preview(db, [row], ADMIN, TODAY)
    return p, {"client": p["client"], "po": p["po"], "invoice": p["invoice"], "date_text": p["date_text"],
               "items": [{"row": i["row"], "sku": i["sku"], "qty": i["qty"], "unit_price": i["unit_price"]} for i in p["items"]]}


def body_edit(p, was, **change):
    b = {"request_id": rid(), "shown": [i["row"] for i in p["items"]], "was": was, "client": p["client"], "po": p["po"],
         "invoice_no": p["invoice"], "date": p["date"],
         "items": [{"row": i["row"], "sku": i["sku"], "qty": i["qty"], "unit_price": i["unit_price"]} for i in p["items"]]}
    b.update(change)
    return b


def test_list_and_preview(data):
    got = de.listing(data, "", None, TODAY)
    twice = next(g for g in got if g["rows"] == "14–18")
    assert (twice["client"], twice["po"], twice["invoice"], twice["date"], twice["qty"]) == (
        "BIG CUSTOMER LTD", "BY MAIL", "AEE/3/26-27", "2026-11-15", 2)
    po77 = next(g for g in got if g["rows"] == "11")
    assert po77["order_number"] == "AEE/ORD/1" and po77["items"][0]["part_number"] == "P-AE1"
    assert [g["rows"] for g in de.listing(data, "po-77", None, TODAY)] == ["11"]
    assert all(g["date"] is None or g["date"] >= "2026-11-09" for g in de.listing(data, "", 30, TODAY))
    p, _ = look(data, 18)                                    # any row of it: the whole dispatch
    assert [i["row"] for i in p["items"]] == [14, 18] and p["can_change"] and p["stock"] == {"AE2": 0}
    assert p["items"][0]["counts_for"][0]["order_number"] == "AEE/ORD/1" and not p["items"][0]["locked"]
    assert not de.preview(data, [14], ACCOUNTS, TODAY)["can_change"]
    with pytest.raises(se.EditError):
        de.preview(data, [4], ADMIN, TODAY)                  # an In row is not a dispatch
    with pytest.raises(se.EditError):
        de.preview(data, [11, 12], ADMIN, TODAY)             # two dispatches


def test_edit_writes_only_what_changed_and_undo(data):
    p, was = look(data, 14)
    lp = FakeLP()
    b = body_edit(p, was, invoice_no="AEE/4/26-27", date="2026-11-16",
                  items=[{"row": 14, "sku": "AE2", "qty": 1, "unit_price": 120}, {"row": 18, "sku": "ae3", "qty": 2, "unit_price": None}],
                  note="wrong item typed")
    out = de.edit(data, lp, b, STAFF, today=TODAY)
    assert out["status"] == "ok" and out["cells"] == 7 and out["rows"] == 2
    assert "AE2: SKU AE2 → AE3, Qty 1 → 2" in out["changes"] and "Invoice no.: AEE/3/26-27 → AEE/4/26-27" in out["changes"]
    (_, tab, rows), = lp.edits
    assert tab == "In/Out (Manual)1"
    assert rows[0] == {"row": 14, "expect": {"B": "AE2", "C": "Out", "D": "15/11/2026", "E": "1", "K": "BIG CUSTOMER LTD",
                                             "L": "AEE/3/26-27", "J": "BY MAIL", "N": ""},
                       "set": {"L": "AEE/4/26-27", "D": "2026-11-16", "N": 120.0}}
    assert rows[1]["set"] == {"L": "AEE/4/26-27", "D": "2026-11-16", "B": "AE3", "E": 2.0}
    m14, m18 = move(data, 14), move(data, 18)
    assert (m14["invoice_no"], m14["move_date"], m14["unit_price"]) == ("AEE/4/26-27", date(2026, 11, 16), 120)
    assert (m18["sku"], m18["qty"], m18["part_number"]) == ("AE3", 2, "P-AE3")
    card, = actions(data, kind="dispatch")["actions"]
    assert card["title"] == "changed the dispatch to BIG CUSTOMER LTD" and card["kind"] == "dispatch"
    assert card["lines"][:2] == ["Our invoice no.: AEE/3/26-27 → AEE/4/26-27", "Date: 15/11/2026 → 16/11/2026"]
    assert "AE3 (row 18): SKU AE2 → AE3 · Qty 1 → 2" in card["lines"]
    assert not actions(data, kind="purchase")["actions"] and not actions(data, kind="order")["actions"]
    assert de.edit(data, lp, b, STAFF, today=TODAY)["already"] and len(lp.edits) == 1
    lp2 = FakeLP()
    se.undo(data, b["request_id"], STAFF, lambda: None, lambda: lp2, TODAY)
    (_, _, back), = lp2.edits
    assert back[1]["expect"]["B"] == "AE3" and back[1]["set"] == {"L": "AEE/3/26-27", "D": "15/11/2026", "B": "AE2", "E": 1.0}
    m14, m18 = move(data, 14), move(data, 18)
    assert (m14["invoice_no"], m14["move_date"], m14["unit_price"]) == ("AEE/3/26-27", date(2026, 11, 15), None)
    assert (m18["sku"], m18["qty"]) == ("AE2", 1)


def test_edit_client_po_date_follow_into_the_picklist(data):
    """The saved picklist's Edit / Delete buttons check that the rows they open are still this picklist's (client, PO,
    SKUs): a client / PO / date changed here must change the saved picklist too, or the next Edit is refused."""
    data.execute("""INSERT INTO picklists (request_id, status, order_number, customer, po_number, sheet_client, pick_date,
                                           items, first_row, rows)
                    VALUES (%s, 'sent', 'AEE/ORD/1', 'BIG CUSTOMER LTD', 'BY MAIL', 'BIG CUSTOMER LTD', '2026-11-15',
                            '[{"sku": "AE2", "qty": 1}]', 14, 1)""", (rid(),))
    # another picklist whose saved row number is stale (rows moved by hand): row 14 is NOT its item (AE9 there then)
    data.execute("""INSERT INTO picklists (request_id, status, order_number, customer, po_number, sheet_client, pick_date,
                                           items, first_row, rows)
                    VALUES (%s, 'sent', 'AEE/ORD/9', 'NINE LTD', 'PO-9', 'NINE LTD', '2026-11-01',
                            '[{"sku": "AE9", "qty": 4}]', 14, 1)""", (rid(),))
    data.commit()
    p, was = look(data, 14)
    out = de.edit(data, FakeLP(), body_edit(p, was, client="OTHER CLIENT", po="PO-NEW", date="2026-11-16"), STAFF, today=TODAY)
    assert out["status"] == "ok"
    stale = data.execute("SELECT sheet_client, po_number, items FROM picklists WHERE order_number = 'AEE/ORD/9'").fetchone()
    assert (stale["sheet_client"], stale["po_number"], stale["items"]) == ("NINE LTD", "PO-9", [{"sku": "AE9", "qty": 4}])
    assert not any(g["saved_here"] and g["client"] == "NINE LTD" for g in de.listing(data, "", None, TODAY))
    pl = data.execute("SELECT sheet_client, po_number, pick_date, customer FROM picklists WHERE order_number = 'AEE/ORD/1'").fetchone()
    assert (pl["sheet_client"], pl["po_number"], pl["pick_date"], pl["customer"]) == (
        "OTHER CLIENT", "PO-NEW", date(2026, 11, 16), "BIG CUSTOMER LTD")


def test_client_must_be_in_column_k_list(data):
    p, was = look(data, 12)
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), body_edit(p, was, client="Big Customer"), ADMIN, clients=["BIG CUSTOMER LTD", "ALPHA"],
                today=TODAY)
    assert e.value.extra["code"] == "client_not_in_list" and e.value.extra["suggest"] == "BIG CUSTOMER LTD"
    lp = FakeLP()
    de.edit(data, lp, body_edit(p, was, client="alpha", po="4500999"), ADMIN, clients=lambda: ["BIG CUSTOMER LTD", "ALPHA"],
            today=TODAY)
    assert lp.edits[0][2][0]["set"] == {"K": "ALPHA", "J": "4500999"}       # the list's own spelling
    assert (move(data, 12)["party"], move(data, 12)["ref"]) == ("ALPHA", "4500999")
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), body_edit(*look(data, 11), client="OLD STOCK"), ADMIN, today=TODAY)
    assert "not a sale" in str(e.value)
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), body_edit(*look(data, 11), po="RETURN-1"), ADMIN, today=TODAY)
    assert "not a sale" in str(e.value)
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), body_edit(*look(data, 11), date="2026-12-10"), ADMIN, today=TODAY)
    assert "after today" in str(e.value)


def test_edit_refuses_what_changed_meanwhile(data):
    p, was = look(data, 14)
    stale = {**was, "items": [{**was["items"][0], "qty": 3}, was["items"][1]]}
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), body_edit(p, stale, invoice_no="X1"), ADMIN, today=TODAY)
    assert e.value.extra["code"] == "changed" and "row 14" in str(e.value)
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), {**body_edit(p, was, invoice_no="X1"), "shown": [14]}, ADMIN, today=TODAY)
    assert e.value.extra["code"] == "changed"
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), body_edit(p, was), ADMIN, today=TODAY)
    assert "Nothing was changed." in str(e.value)
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), body_edit(p, was, invoice_no="X1"), ACCOUNTS, today=TODAY)
    assert e.value.status_code == 403
    assert not data.execute("SELECT 1 FROM sheet_edits").fetchone()


def test_marked_in_tally_is_blocked(data):
    key = next(g["key"] for g in accounts.entries(data, "sale", "all", today=TODAY)["rows"] if g["rows"] == "11")
    accounts.mark(data, "sale", key, "SV-9", "acc", today=TODAY)
    p, was = look(data, 11)
    assert not p["can_change"] and p["tally"]["voucher"] == "SV-9" and "Undo on the Accounts page" in p["why_not"]
    assert next(g for g in de.listing(data, "", None, TODAY) if g["rows"] == "11")["tally"]["voucher"] == "SV-9"
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), body_edit(p, was, invoice_no="X"), ADMIN, today=TODAY)
    assert e.value.extra["code"] == "tally"
    with pytest.raises(se.EditError) as e:
        de.delete(data, FakeLP(), {"request_id": rid(), "shown": [11], "was": was, "rows": [11], "reason": "twice"}, ADMIN)
    assert e.value.extra["code"] == "tally"
    assert not data.execute("SELECT 1 FROM sheet_edits").fetchone()


def test_return_locks_qty_and_delete(data):
    data.execute("""INSERT INTO order_returns (order_number, customer, items, status, request_id)
                    VALUES ('AEE/ORD/1', 'BIG CUSTOMER LTD', '[{"sku": "AE2", "qty": 1}]', 'transit', %s)""", (rid(),))
    data.commit()
    p, was = look(data, 14)
    assert "has a return (RETURN-AEE/ORD/1" in p["items"][0]["locked"]
    with pytest.raises(se.EditError) as e:
        de.edit(data, FakeLP(), body_edit(p, was, items=[{"row": 14, "sku": "AE2", "qty": 2, "unit_price": None},
                                                         {"row": 18, "sku": "AE2", "qty": 1, "unit_price": None}]), ADMIN, today=TODAY)
    assert "Only its price and the invoice no." in str(e.value)
    lp = FakeLP()
    de.edit(data, lp, body_edit(p, was, invoice_no="AEE/9/26-27",
                                items=[{"row": 14, "sku": "AE2", "qty": 1, "unit_price": 99},
                                       {"row": 18, "sku": "AE2", "qty": 1, "unit_price": 99}]), ADMIN, today=TODAY)
    assert lp.edits[0][2][0]["set"] == {"L": "AEE/9/26-27", "N": 99.0}
    p, was = look(data, 14)
    with pytest.raises(se.EditError) as e:
        de.delete(data, FakeLP(), {"request_id": rid(), "shown": [14, 18], "was": was, "rows": [18], "reason": "twice"}, ADMIN)
    assert "can't be deleted" in str(e.value)


def test_delete_one_item_and_picklist_follows(data):
    data.execute("""INSERT INTO picklists (request_id, status, order_number, customer, pick_date, items, first_row, rows)
                    VALUES (%s, 'sent', 'AEE/ORD/1', 'BIG CUSTOMER LTD', '2026-11-15',
                            '[{"sku": "AE2", "qty": 1}, {"sku": "AE9", "qty": 1}, {"sku": "AE2", "qty": 1}]', 16, 3)""",
                 (rid(),))
    data.commit()
    p, was = look(data, 14)
    before = [(r["sheet_row"], r["sku"]) for r in data.execute(
        "SELECT sheet_row, sku FROM stock_moves WHERE source = 'manual' ORDER BY sheet_row").fetchall()]
    pk = FakeLP()
    b = {"request_id": rid(), "shown": [14, 18], "was": was, "rows": [18], "reason": "twice", "note": "typed twice"}
    out = de.delete(data, pk, b, STAFF)
    assert out == {"status": "ok", "rows": 1, "whole": False, "deleted": ["AE2 × 1"]}
    assert pk.deletes == [(b["request_id"], [{"row": 18, "expect": {"B": "AE2", "C": "Out", "D": "15/11/2026", "E": "1",
                                                                    "K": "BIG CUSTOMER LTD", "J": "BY MAIL"}}])]
    after = [(r["sheet_row"], r["sku"]) for r in data.execute(
        "SELECT sheet_row, sku FROM stock_moves WHERE source = 'manual' ORDER BY sheet_row").fetchall()]
    assert after == [(n - (1 if n > 18 else 0), s) for n, s in before if n != 18]
    pl = data.execute("SELECT first_row, rows, items FROM picklists").fetchone()
    assert (pl["first_row"], pl["rows"], [i["sku"] for i in pl["items"]]) == (16, 2, ["AE2", "AE9"])
    kept = data.execute("SELECT what, sheet_row, sku, reason FROM deleted_rows ORDER BY id").fetchall()
    assert [(k["what"], k["sheet_row"], k["sku"]) for k in kept] == [("In/Out (Manual)1", 18, "AE2"), ("picklists", 16, "")]
    assert kept[0]["reason"] == "Dispatch items deleted: Entered twice · typed twice"
    card, = actions(data, kind="dispatch")["actions"]
    assert card["title"] == "deleted items of the dispatch to BIG CUSTOMER LTD"
    assert card["lines"] == ["Deleted row 18: Out AE2 × 1 on 15/11/2026 · client BIG CUSTOMER LTD · PO BY MAIL · invoice AEE/3/26-27"]
    assert not actions(data, kind="order")["actions"]
    assert de.delete(data, FakeLP(), b, STAFF)["already"]


def test_delete_whole_dispatch_after_a_lost_answer(data):
    p, was = look(data, 14)
    pk = FakeLP(KitSheetNoAnswer("timed out"))
    b = {"request_id": rid(), "shown": [14, 18], "was": was, "rows": [14, 18], "reason": "other", "note": "test entry"}
    with pytest.raises(se.EditError) as e:
        de.delete(data, pk, b, ADMIN)
    assert e.value.extra["code"] == "no_answer" and "press Delete again" in str(e.value)
    assert move(data, 14)["sku"] == "AE2"
    out = de.delete(data, pk, b, ADMIN)
    assert out["rows"] == 2 and out["whole"] and len(pk.deletes) == 2 and pk.deletes[0] == pk.deletes[1]
    assert move(data, 14)["sku"] == "AE1" and move(data, 14)["party"] == "X"     # rows 15.. moved up by one, 19.. by two
    card = actions(data, kind="dispatch")["actions"][0]
    assert card["title"] == "deleted the dispatch to BIG CUSTOMER LTD" and card["status"] == "saved"
    with pytest.raises(se.EditError):
        de.delete(data, FakeLP(), {**b, "request_id": rid(), "reason": ""}, ADMIN)


def test_api_routes(data, monkeypatch):
    from fastapi.testclient import TestClient

    from app import api
    monkeypatch.setattr(api, "connect", lambda: _Same(data))
    c = TestClient(api.app)
    r = c.get("/dispatch/history", params={"days": 0, "q": "BY MAIL"})
    assert r.status_code == 200 and {g["rows"] for g in r.json()["dispatches"]} >= {"12", "14–18"}
    r = c.post("/dispatch/change/preview", json={"rows": [18]})
    assert r.status_code == 200 and [i["row"] for i in r.json()["items"]] == [14, 18]
    r = c.post("/dispatch/change/preview", json={"rows": [4]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "changed"


class _Same:
    """connect() for the API test: the test's own connection (not closed)."""
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *a):
        return False

