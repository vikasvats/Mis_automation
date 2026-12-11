"""Save Picklist: more of an item sent today goes on its own Out row (the user's decision of 2026-12-11).

Test data of tests/test_dashboard.py + row 19: AE1 Out 23/11/2026 (today) qty 3 BIG CUSTOMER LTD PO-77 price 10.
Order AEE/ORD/1: AE1 x10 (Order_Log row 2): sent 3 (row 11) + 3 (row 19) + 2 (row 12, by client) = 8; AE2 x2: all sent.
"""
import json
import uuid
from contextlib import contextmanager
from datetime import date

import pytest

from app import dashboard as d
from app import picklist_merge as pm
from app import picklist_save as ps
from app import sheet_edit as se
from app.local_purchase_sheet import LocalPurchaseSheetNoAnswer
from tests.test_dashboard import IMPORT, MANUAL, ORDERS, FakePickSheet, data, m, ol  # noqa: F401
from tests.test_purchase_edit import STAFF, FakeLP, move

TODAY = date(2026, 11, 23)


@pytest.fixture
def day(data):  # noqa: F811
    ps.clear_options_cache()
    out = m("AE1", "Out", "23/11/2026", "3", "BIG CUSTOMER LTD", "PO-77", "", "10")
    d.sync_moves(data, manual=MANUAL + [out], imported=IMPORT)
    data.execute("""INSERT INTO picklists (request_id, status, order_number, customer, po_number, pick_date, items, first_row,
                    rows, transport, message) VALUES (%s, 'sent', 'AEE/ORD/1', 'BIG CUSTOMER LTD', 'PO-77', %s, %s, 19, 1,
                    'VRL', 'old note')""", (uuid.uuid4(), TODAY, json.dumps([{"sku": "AE1", "qty": "3", "over": False}])))
    data.commit()
    return data


def req(items=None, **kw):
    return {"request_id": str(uuid.uuid4()), "order_number": "AEE/ORD/1", "date": TODAY.isoformat(),
            "items": items or [{"sku": "AE1", "qty": 2, "row": 2, "sent": 8}], **kw}


def planned(db, b):
    return [{"row": e["row"], **e["merge"]} for e in pm.plan(db, b, TODAY) if e["merge"]]


def test_more_of_an_item_sent_today_updates_its_row(day):
    b = req(transport="SAFE", remark="")
    b["merge"] = planned(day, b)
    assert b["merge"] == [{"row": 2, "inout_row": 19, "old": 3, "new": 5}]
    pick, lp = FakePickSheet(), FakeLP()
    r = pm.save(day, pick, lambda: lp, b, STAFF, TODAY)
    assert r["status"] == "ok" and r["merged"] == [{"sku": "AE1", "inout_row": 19, "old": 3, "new": 5}]
    assert pick.calls == [] and len(lp.edits) == 1                 # no new Out row
    row = lp.edits[0][2][0]
    assert row["row"] == 19 and row["set"] == {"E": 5.0} and row["expect"]["E"] == "3" and row["expect"]["J"] == "PO-77"
    assert (move(day, 19)["qty"], move(day, 19)["qty_text"]) == (5, "5")
    ln = next(x for x in d.picklist(day, "AEE/ORD/1")["lines"] if x["sheet_row"] == 2)
    assert (ln["sent"], ln["to_send"]) == (10, 0)
    p = day.execute("SELECT * FROM picklists").fetchall()
    assert len(p) == 1 and p[0]["items"][0]["qty"] == "5" and (p[0]["transport"], p[0]["message"]) == ("SAFE", "old note")
    e = day.execute("SELECT * FROM sheet_edits").fetchone()
    assert (e["sheet_row"], e["col"], e["old_value"], e["new_value"], e["status"], e["username"]) == (19, "E", "3", "5", "written", "ramesh")
    # the same save again (its answer was lost on the way to the page): refused, never 5 -> 7
    with pytest.raises(se.EditError) as x:
        pm.save(day, pick, lambda: lp, b, STAFF, TODAY)
    assert x.value.extra["code"] == "plan_changed" and len(lp.edits) == 1 and move(day, 19)["qty"] == 5


@pytest.mark.parametrize("sql, why", [
    ("UPDATE stock_moves SET move_date = '2026-11-22', date_text = '22/11/2026' WHERE sheet_row = 19 AND source = 'manual'", "sent on 22/11/2026"),
    ("UPDATE stock_moves SET invoice_no = 'AEE/9' WHERE sheet_row = 19 AND source = 'manual'", "already has an invoice no."),
    ("UPDATE stock_moves SET unit_price = 11 WHERE sheet_row = 19 AND source = 'manual'", "the price changed"),
    ("UPDATE stock_moves SET unit_price = NULL WHERE sheet_row = 19 AND source = 'manual'", "the price changed"),
    ("UPDATE stock_moves SET ref = '' WHERE sheet_row = 19 AND source = 'manual'", "the earlier Out row is not only this item's"),
])
def test_anything_else_is_a_new_row(day, sql, why):
    day.execute(sql)
    day.commit()
    sent = next(x for x in d.picklist(day, "AEE/ORD/1")["lines"] if x["sheet_row"] == 2)["sent"]
    e = pm.plan(day, req([{"sku": "AE1", "qty": 1, "row": 2, "sent": sent}]), TODAY)[0]
    assert e["merge"] is None and e["why"] == why


def test_another_client_or_date_is_a_new_row(day):
    assert planned(day, req(sheet_client="OTHER CO")) == [] and planned(day, req(date="2026-11-22")) == []


def test_item_with_a_return_is_a_new_row(day):
    day.execute("""INSERT INTO order_returns (request_id, order_number, customer, items, status)
                   VALUES (%s, 'AEE/ORD/1', 'BIG CUSTOMER LTD', %s, 'transit')""",
                (uuid.uuid4(), json.dumps([{"sku": "AE1", "qty": 1}])))
    day.commit()
    e = pm.plan(day, req(), TODAY)[0]
    assert e["merge"] is None and e["why"] == "has a return / replacement"


def test_a_row_that_serves_two_items_is_a_new_row(day):
    rows = [ol("AEE/ORD/1", "2026-11-01", "BIG CUSTOMER LTD", "PO-77", "AE1", 6),
            ol("AEE/ORD/1", "2026-11-01", "BIG CUSTOMER LTD", "PO-77", "AE1", 9)]
    d.sync_order_log(day, answer={**ORDERS, "rows": rows})
    ln = [x for x in d.picklist(day, "AEE/ORD/1")["lines"] if x["to_send"]]
    assert len(ln) == 1 and ln[0]["sent"] > 0                # row 19: 1 for the first item, 2 for this one
    e = pm.plan(day, req([{"sku": "AE1", "qty": 1, "row": ln[0]["sheet_row"]}]), TODAY)[0]
    assert e["merge"] is None and e["why"]


def test_update_and_new_row_in_one_save(day):
    rows = ORDERS["rows"] + [ol("AEE/ORD/1", "2026-11-01", "BIG CUSTOMER LTD", "PO-77", "AE3", 6)]
    d.sync_order_log(day, answer={**ORDERS, "rows": rows})
    b = req([{"sku": "AE1", "qty": 2, "row": 2, "sent": 8}, {"sku": "AE3", "qty": 6, "row": 5, "sent": 0}])
    b["merge"] = planned(day, b)
    # the new rows are asked about / refused first: the existing row is not touched then
    r = pm.save(day, FakePickSheet(clients=["SOMEBODY"]), lambda: FakeLP(), b, STAFF, TODAY)
    assert r["status"] == "client_not_in_list" and move(day, 19)["qty"] == 3
    ps.clear_options_cache()
    pick, lp = FakePickSheet(), FakeLP()
    r = pm.save(day, pick, lambda: lp, b, STAFF, TODAY)
    assert [i["sku"] for i in pick.calls[-1][1]["items"]] == ["AE3"] and r["picklist"]["rows"] == 1
    assert len(r["merged"]) == 1 and move(day, 19)["qty"] == 5


def test_new_rows_saved_but_the_update_fails(day):
    rows = ORDERS["rows"] + [ol("AEE/ORD/1", "2026-11-01", "BIG CUSTOMER LTD", "PO-77", "AE3", 6)]
    d.sync_order_log(day, answer={**ORDERS, "rows": rows})
    b = req([{"sku": "AE1", "qty": 2, "row": 2, "sent": 8}, {"sku": "AE3", "qty": 6, "row": 5, "sent": 0}])
    b["merge"] = planned(day, b)
    lp = FakeLP({"status": "changed", "mismatches": ["row 19 column E"]})
    r = pm.save(day, FakePickSheet(), lambda: lp, b, STAFF, TODAY)
    assert r["status"] == "ok" and r["picklist"] and "changed meanwhile" in r["merge_error"] and move(day, 19)["qty"] == 3


def test_lost_answer_then_save_again_uses_the_same_id(day):
    b = req()
    b["merge"] = planned(day, b)
    lp = FakeLP(LocalPurchaseSheetNoAnswer("timeout"))
    with pytest.raises(se.EditError) as x:
        pm.save(day, FakePickSheet(), lambda: lp, b, STAFF, TODAY)
    assert x.value.extra["code"] == "no_answer" and move(day, 19)["qty"] == 3
    pm.save(day, FakePickSheet(), lambda: lp, b, STAFF, TODAY)
    assert lp.edits[0][0] == lp.edits[1][0] and move(day, 19)["qty"] == 5      # the script does one id once


def test_old_page_or_changed_row_writes_nothing(day):
    b = req()
    b["merge"] = planned(day, b)
    with pytest.raises(se.EditError):                                           # the page's "sent" is old
        pm.plan(day, req([{"sku": "AE1", "qty": 2, "row": 2, "sent": 5}]), TODAY)
    day.execute("UPDATE stock_moves SET qty = 4, qty_text = '4' WHERE sheet_row = 19 AND source = 'manual'")
    day.commit()
    pick, lp = FakePickSheet(), FakeLP()
    with pytest.raises(se.EditError):
        pm.save(day, pick, lambda: lp, b, STAFF, TODAY)
    assert pick.calls == [] and lp.edits == []


def test_through_the_web(day, monkeypatch):
    from fastapi.testclient import TestClient

    from app import api, picklist_sheet

    @contextmanager
    def conn():
        yield day
    real = date.today()
    day.execute("UPDATE stock_moves SET move_date = %s, date_text = %s WHERE sheet_row = 19 AND source = 'manual'",
                (real, f"{real:%d/%m/%Y}"))
    day.commit()
    lp = FakeLP()
    monkeypatch.setattr(api, "connect", conn)
    monkeypatch.setattr(picklist_sheet, "get_picklist_sheet", lambda: FakePickSheet())
    monkeypatch.setattr(api, "_lp_sheet", lambda: lp)
    monkeypatch.setattr(api, "_refresh_after_save", lambda: None)
    c = TestClient(api.app)
    b = req()
    b["date"] = None
    got = c.post("/picklist/plan", json=b)
    assert got.status_code == 200, got.text
    e = got.json()["items"][0]
    r = c.post("/picklist/save", json={**b, "merge": [{"row": e["row"], **e["merge"]}]})
    assert r.status_code == 200 and r.json()["merged"][0]["new"] == 5, r.text
    r = c.post("/picklist/save", json={**b, "merge": [{"row": e["row"], **e["merge"]}]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "plan_changed" and len(lp.edits) == 1
