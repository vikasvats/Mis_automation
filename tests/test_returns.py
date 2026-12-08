"""Return Order + Replacement Order (app/returns.py): in transit -> Received (In rows RETURN-<order>), replacements
(Out rows REPLACE-<order>), and how those rows count on the dashboard."""
import uuid
from datetime import date

import pytest

from app import dashboard as d
from app import returns as rt
from app.local_purchase_sheet import LocalPurchaseSheetError
from tests.test_dashboard import IMPORT, MANUAL, FakeLPSheet, FakePickSheet, data, m  # noqa: F401  (data = the fixture)

TODAY = date(2026, 11, 23)


def rid():
    return str(uuid.uuid4())


def rows_of(db, order="AEE/ORD/1"):
    return {ln["sku"]: ln for ln in rt.order_view(db, order)["lines"]}


def test_order_view(data):
    v = rt.order_view(data, "AEE/ORD/1")
    assert (v["customer"], v["po_number"]) == ("BIG CUSTOMER LTD", "PO-77")
    ln = {x["sku"]: x for x in v["lines"]}
    assert (ln["AE1"]["ordered"], ln["AE1"]["sent"], ln["AE1"]["returned"], ln["AE1"]["can_return"]) == (10, 5, 0, 10)
    assert v["returns"] == [] and v["replacements"] == [] and v["reasons"]["wrong_part"] == "Wrong part / SKU"
    with pytest.raises(rt.ReturnError, match="not in Order_Log") as e:
        rt.order_view(data, "AEE/ORD/999")
    assert e.value.status_code == 404


def test_return_in_transit_then_received(data):
    ae1 = rows_of(data)["AE1"]["sheet_row"]
    base = {"order_number": "AEE/ORD/1", "request_id": rid(), "transport": " VRL  Logistics ", "lr_no": "5521", "note": "2 boxes"}
    # checks: nothing is saved
    with pytest.raises(rt.ReturnError, match="choose the reason"):
        rt.save_return(data, {**base, "items": [{"sheet_row": ae1, "qty": 3, "reason": ""}]}, "ramesh")
    with pytest.raises(rt.ReturnError, match="write what the reason is"):
        rt.save_return(data, {**base, "items": [{"sheet_row": ae1, "qty": 3, "reason": "other"}]}, "ramesh")
    with pytest.raises(rt.ReturnError, match="more than can come back"):
        rt.save_return(data, {**base, "items": [{"sheet_row": ae1, "qty": 11, "reason": "damaged"}]}, "ramesh")
    with pytest.raises(rt.ReturnError, match="not an item of"):
        rt.save_return(data, {**base, "items": [{"sheet_row": 99999, "qty": 1, "reason": "damaged"}]}, "ramesh")
    with pytest.raises(rt.ReturnError, match="twice"):
        rt.save_return(data, {**base, "items": [{"sheet_row": ae1, "qty": 1, "reason": "damaged"},
                                                {"sheet_row": ae1, "qty": 1, "reason": "damaged"}]}, "ramesh")
    assert rt.list_returns(data) == []
    # saved: in transit, nothing written anywhere
    r = rt.save_return(data, {**base, "items": [{"sheet_row": ae1, "qty": 3, "reason": "wrong_part"}]}, "ramesh")["return"]
    assert (r["status"], r["status_text"], r["ref"], r["created_by"]) == ("transit", "In transit", "RETURN-AEE/ORD/1", "ramesh")
    assert r["items"][0] | {} == {**r["items"][0], "sku": "AE1", "qty": 3, "unit_price": 10, "reason_text": "Wrong part / SKU"}
    assert r["value"] == 30
    assert (r["transport"], r["lr_no"], r["note"]) == ("VRL Logistics", "5521", "2 boxes")
    assert [x["id"] for x in rt.list_returns(data, q="5521")] == [r["id"]]   # found by the LR number
    assert [x["id"] for x in rt.list_returns(data, q="vrl")] == [r["id"]]
    again = rt.save_return(data, {**base, "items": [{"sheet_row": ae1, "qty": 3, "reason": "wrong_part"}]}, "ramesh")
    assert again["already"] and again["return"]["id"] == r["id"]            # a double click saves once
    assert rows_of(data)["AE1"]["can_return"] == 7                          # 10 - 3 on a return
    with pytest.raises(rt.ReturnError, match="more than can come back"):
        rt.save_return(data, {"order_number": "AEE/ORD/1", "request_id": rid(),
                              "items": [{"sheet_row": ae1, "qty": 8, "reason": "extra_qty"}]}, "ramesh")

    # Received: the client must be in the Local Purchase form's party list (its own spelling is used)
    sheet = FakeLPSheet(parties=("GRAND EXPORT",))
    ans = rt.receive_return(data, sheet, r["id"], {"date": "2026-11-23"}, "store", TODAY)
    assert ans["status"] == "party_not_in_list" and ans["parties"] == ["GRAND EXPORT"] and sheet.calls == []
    with pytest.raises(rt.ReturnError, match="future"):
        rt.receive_return(data, FakeLPSheet(parties=("Big Customer Ltd",)), r["id"], {"date": "2026-11-24"}, "store", TODAY)
    sheet = FakeLPSheet(parties=("GRAND EXPORT", "Big Customer Ltd"))
    got = rt.receive_return(data, sheet, r["id"], {"date": "2026-11-22"}, "store", TODAY)["return"]
    (req, entry, confirm, check_only), = sheet.calls
    assert entry == {"party": "Big Customer Ltd", "invoice_date": "2026-11-22", "invoice_no": "RETURN-AEE/ORD/1",
                     "items": [{"sku": "AE1", "quantity": 3.0, "unit_price": 10.0}]}
    assert confirm is True and check_only is False      # a 2nd return of the same order is never "a duplicate invoice"
    assert (got["status"], got["received_by"], got["received_date"], got["first_row"], got["rows"]) == \
        ("received", "store", "2026-11-22", 24000, 1)
    assert rt.receive_return(data, sheet, r["id"], {}, "store", TODAY)["already"] and len(sheet.calls) == 1
    with pytest.raises(rt.ReturnError, match="can't be cancelled"):
        rt.cancel_return(data, r["id"], "", "ramesh")
    assert rt.by_order(data, ["AEE/ORD/1", "AEE/ORD/2"]) == {"AEE/ORD/1": {"returns": 1, "transit": 0}}


def test_receive_without_answer_is_retried_safely(data):
    ae2 = rows_of(data)["AE2"]["sheet_row"]
    r = rt.save_return(data, {"order_number": "AEE/ORD/1", "request_id": rid(),
                              "items": [{"sheet_row": ae2, "qty": 1, "reason": "damaged"}]}, "ramesh")["return"]
    sheet = FakeLPSheet(parties=("BIG CUSTOMER LTD",))
    # 1) the script answered with an error: nothing was written -> back in transit, a fresh try later
    sheet.fail = LocalPurchaseSheetError("Party ... is not in the Party dropdown of column K")
    with pytest.raises(rt.ReturnError, match="Nothing was written"):
        rt.receive_return(data, sheet, r["id"], {"date": "2026-11-20"}, "store", TODAY)
    v = rt.list_returns(data)[0]
    assert v["status"] == "transit" and not v["maybe_written"] and "dropdown" in v["error"]
    # 2) sent but no answer: maybe written -> "Being received"; can't be cancelled; the retry re-sends the SAME request
    sheet.fail = LocalPurchaseSheetError("Could not reach the Local Purchase form: timeout")
    with pytest.raises(rt.ReturnError, match="can't be written twice"):
        rt.receive_return(data, sheet, r["id"], {"date": "2026-11-21"}, "store", TODAY)
    v = rt.list_returns(data, status="transit")[0]
    assert v["status"] == "receiving" and v["maybe_written"]
    with pytest.raises(rt.ReturnError, match="Press Received again first"):
        rt.cancel_return(data, r["id"], "", "ramesh")
    first_id = sheet.calls[-1][0]
    sheet.fail = None
    got = rt.receive_return(data, sheet, r["id"], {"date": "2026-11-23"}, "store", TODAY)["return"]
    assert sheet.calls[-1][0] == first_id and got["received_date"] == "2026-11-21"   # same request, same date
    assert got["status"] == "received"


def test_cancel_return(data):
    ae1 = rows_of(data)["AE1"]["sheet_row"]
    r = rt.save_return(data, {"order_number": "AEE/ORD/1", "request_id": rid(),
                              "items": [{"sheet_row": ae1, "qty": 10, "reason": "cancelled"}]}, "ramesh")["return"]
    assert rows_of(data)["AE1"]["can_return"] == 0
    c = rt.cancel_return(data, r["id"], "client kept them", "admin")["return"]
    assert (c["status"], c["cancelled_by"], c["cancel_note"]) == ("cancelled", "admin", "client kept them")
    assert rows_of(data)["AE1"]["can_return"] == 10                         # a cancelled return frees the quantity
    with pytest.raises(rt.ReturnError, match="cancelled"):
        rt.receive_return(data, FakeLPSheet(parties=("BIG CUSTOMER LTD",)), r["id"], {}, "store", TODAY)
    assert rt.by_order(data, ["AEE/ORD/1"]) == {"AEE/ORD/1": {"returns": 0, "transit": 0}}


def test_replacement_out_rows(data):
    ae1 = rows_of(data)["AE1"]["sheet_row"]
    ret = rt.save_return(data, {"order_number": "AEE/ORD/1", "request_id": rid(),
                                "items": [{"sheet_row": ae1, "qty": 2, "reason": "wrong_part"}]}, "ramesh")["return"]
    assert rt.list_returns(data)[0]["replacements_sent"] == 0
    sheet = FakePickSheet()
    base = {"order_number": "AEE/ORD/1", "request_id": rid(), "return_id": ret["id"], "date": "2026-11-23",
            "note": "right part this time"}
    with pytest.raises(rt.ReturnError, match="not in the ITEM LIST"):
        rt.save_replacement(data, sheet, {**base, "items": [{"sku": "ZZ999", "qty": 1}]}, "ramesh", TODAY)
    with pytest.raises(rt.ReturnError, match="more than 0"):
        rt.save_replacement(data, sheet, {**base, "items": [{"sku": "AE2", "qty": 0}]}, "ramesh", TODAY)
    with pytest.raises(rt.ReturnError, match="not a return of this order"):
        rt.save_replacement(data, sheet, {**base, "order_number": "AEE/ORD/2", "items": [{"sku": "AE2", "qty": 1}]},
                            "ramesh", TODAY)
    assert sheet.calls == []
    items = [{"sku": "ae2", "was_sku": "AE1", "qty": 2, "unit_price": 10}]
    rep = rt.save_replacement(data, sheet, {**base, "items": items}, "ramesh", TODAY)["replacement"]
    (req, pick, check_only), = sheet.calls
    assert pick == {"client": "BIG CUSTOMER LTD", "po_number": "REPLACE-AEE/ORD/1", "date": "2026-11-23",
                    "items": [{"sku": "AE2", "quantity": 2.0, "unit_price": 10.0}]}
    assert (rep["status"], rep["ref"], rep["return_id"], rep["first_row"], rep["items"][0]["was_sku"]) == \
        ("sent", "REPLACE-AEE/ORD/1", ret["id"], 30000, "AE1")
    assert rt.save_replacement(data, sheet, {**base, "items": items}, "ramesh", TODAY)["already"] and len(sheet.calls) == 1
    assert rt.by_order(data, ["AEE/ORD/1"])["AEE/ORD/1"]["replacements"] == 1
    assert rt.list_returns(data)[0]["replacements_sent"] == 1   # the Returns list warns before a second one
    assert rt.order_view(data, "AEE/ORD/1")["replacements"][0]["id"] == rep["id"]


def test_replacement_client_list_and_retry(data):
    sheet = FakePickSheet(clients=["BIG CUSTOMER LIMITED", "OTHER CO"])
    from app.picklist_save import clear_options_cache
    clear_options_cache()
    base = {"order_number": "AEE/ORD/1", "request_id": rid(), "items": [{"sku": "AE1", "qty": 1}]}
    ans = rt.save_replacement(data, sheet, base, "ramesh", TODAY)
    assert ans["status"] == "client_not_in_list" and ans["clients"] == ["BIG CUSTOMER LIMITED", "OTHER CO"]
    assert sheet.calls == []
    sheet.fail = LocalPurchaseSheetError("Could not reach the PICKLIST sheet: timeout")
    with pytest.raises(rt.ReturnError, match="can't be written twice"):
        rt.save_replacement(data, sheet, {**base, "sheet_client": "BIG CUSTOMER LIMITED"}, "ramesh", TODAY)
    v = rt.list_replacements(data)[0]
    assert (v["status"], v["maybe_written"], v["request_id"]) == ("failed", True, base["request_id"])   # "No answer", not "Not sent"
    with pytest.raises(rt.ReturnError, match="already used for other items") as e:    # same form, other items
        rt.save_replacement(data, sheet, {**base, "items": [{"sku": "AE1", "qty": 2}], "sheet_client": "BIG CUSTOMER LIMITED"},
                            "ramesh", TODAY)
    assert e.value.status_code == 409
    sheet.fail = None
    rep = rt.save_replacement(data, sheet, {**base, "sheet_client": "big customer limited"}, "ramesh", TODAY)["replacement"]
    assert rep["status"] == "sent" and rep["sheet_client"] == "BIG CUSTOMER LIMITED"
    assert [c[0] for c in sheet.calls] == [base["request_id"], base["request_id"]]    # the retry = the same request
    assert rt.list_replacements(data)[0]["maybe_written"] is False
    clear_options_cache()


def test_return_and_replace_rows_on_the_dashboard(data):
    # the platform's rows once they are read back from In/Out (Manual)1
    extra = [m("AE1", "In", "22/11/2026", "2", "BIG CUSTOMER LTD", "RETURN-AEE/ORD/1", "", "10"),
             m("AE1", "Out", "22/11/2026", "2", "BIG CUSTOMER LTD", "REPLACE-AEE/ORD/1", "", "10")]
    d.sync_moves(data, manual=MANUAL + extra, imported=IMPORT)
    ln = rows_of(data)["AE1"]
    assert ln["sent"] == 5        # the replacement Out row does not count as delivering the order (still 3 + 2)
    # a return is never a purchase from the client ("last supplier", purchase cost, "came in") ...
    assert d.not_a_supplier("BIG CUSTOMER LTD", "RETURN-AEE/ORD/1") and d.not_a_supplier("X", "Replacement-GRN/1")
    assert d.not_a_supplier("X", " return from megha")
    # ... but the Accounts lists keep them (a credit note / challan may still go into Tally)
    assert not d.not_a_supplier("BIG CUSTOMER LTD", "RETURN-AEE/ORD/1", returns_too=True)
    assert not d.not_a_supplier("BIG CUSTOMER LTD", "PO-77")


@pytest.fixture
def client(data, monkeypatch):
    from contextlib import contextmanager

    from fastapi.testclient import TestClient

    from app import api, local_purchase_sheet, picklist_sheet

    @contextmanager
    def conn():
        yield data
    lp, pk = FakeLPSheet(parties=("BIG CUSTOMER LTD",)), FakePickSheet()
    monkeypatch.setattr(api, "connect", conn)
    monkeypatch.setattr(api, "_refresh_after_save", lambda: None)          # no background read of the real sheets
    monkeypatch.setattr(local_purchase_sheet, "get_local_purchase_sheet", lambda: lp)
    monkeypatch.setattr(picklist_sheet, "get_picklist_sheet", lambda: pk)
    from app.picklist_save import clear_options_cache
    clear_options_cache()
    c = TestClient(api.app)
    c.lp, c.pk = lp, pk
    yield c
    clear_options_cache()


def test_api_return_and_replacement(client, monkeypatch):
    c = client
    v = c.get("/returns/order", params={"order": "AEE/ORD/1"}).json()
    ae1 = next(x for x in v["lines"] if x["sku"] == "AE1")["sheet_row"]
    assert c.get("/returns/order", params={"order": "AEE/ORD/404"}).status_code == 404
    body = {"request_id": rid(), "order_number": "AEE/ORD/1", "items": [{"sheet_row": ae1, "qty": 2, "reason": "damaged"}],
            "transport": "VRL", "lr_no": "LR-77", "note": "2 boxes"}
    bad = c.post("/returns", json={**body, "items": [{"sheet_row": ae1, "qty": 2, "reason": "nope"}]})
    assert bad.status_code == 422 and "reason" in bad.json()["detail"]
    r = c.post("/returns", json=body).json()["return"]
    assert r["status"] == "transit" and c.get("/returns").json()["returns"][0]["id"] == r["id"]
    assert (r["transport"], r["lr_no"], r["note"]) == ("VRL", "LR-77", "2 boxes")   # the API passes all three on
    assert c.get("/returns", params={"status": "received"}).json()["returns"] == []
    got = c.post(f"/returns/{r['id']}/receive", json={"date": date.today().isoformat()}).json()
    assert got["return"]["status"] == "received" and c.lp.calls[0][1]["invoice_no"] == "RETURN-AEE/ORD/1"
    assert c.post(f"/returns/{r['id']}/cancel", json={}).status_code == 422
    rep = c.post("/replacements", json={"request_id": rid(), "order_number": "AEE/ORD/1", "return_id": r["id"],
                                        "items": [{"sku": "AE2", "was_sku": "AE1", "qty": 2}]}).json()
    assert rep["replacement"]["status"] == "sent" and c.pk.calls[0][1]["po_number"] == "REPLACE-AEE/ORD/1"
    assert c.get("/replacements").json()["replacements"][0]["items"][0]["was_sku"] == "AE1"
    assert c.get("/returns/by-order", params={"orders": "AEE/ORD/1,AEE/ORD/2"}).json() == \
        {"AEE/ORD/1": {"returns": 1, "transit": 0, "replacements": 1}}
    # the VPS test copy (READ_ONLY=yes): looking works, saving is refused before anything happens
    monkeypatch.setenv("READ_ONLY", "yes")
    assert c.get("/returns/order", params={"order": "AEE/ORD/1"}).status_code == 200
    assert c.post("/returns", json={**body, "request_id": rid()}).status_code == 423
    assert c.post("/replacements", json={"request_id": rid(), "order_number": "AEE/ORD/1", "items": [{"sku": "AE2", "qty": 1}]}).status_code == 423
    monkeypatch.setenv("READ_ONLY", "no")


def test_received_twice_at_the_same_moment_writes_once(data):
    ae1 = rows_of(data)["AE1"]["sheet_row"]
    r = rt.save_return(data, {"order_number": "AEE/ORD/1", "request_id": rid(),
                              "items": [{"sheet_row": ae1, "qty": 1, "reason": "damaged"}]}, "ramesh")["return"]
    seen = {}

    class Busy(FakeLPSheet):
        def save(self, request_id, entry, confirm_duplicate, check_only=False):
            if not seen:   # while the first is writing, a 2nd person presses Received: shown "Being received", same request
                seen["view"] = rt.list_returns(data)[0]
                seen["second"] = rt.receive_return(data, self, r["id"], {"date": "2026-11-20"}, "other", TODAY)
            return super().save(request_id, entry, confirm_duplicate, check_only)
    sheet = Busy(parties=("BIG CUSTOMER LTD",))
    rt.receive_return(data, sheet, r["id"], {"date": "2026-11-22"}, "store", TODAY)
    assert seen["view"]["in_progress"] and not seen["view"]["maybe_written"]
    assert len({c[0] for c in sheet.calls}) == 1 and len(sheet.saved) == 1        # one request id: written once
    assert seen["second"]["return"]["received_date"] == "2026-11-22"                # the first one's date


def test_received_keeps_the_party_picked_before(data):
    ae1 = rows_of(data)["AE1"]["sheet_row"]
    r = rt.save_return(data, {"order_number": "AEE/ORD/1", "request_id": rid(),
                              "items": [{"sheet_row": ae1, "qty": 1, "reason": "damaged"}]}, "ramesh")["return"]
    sheet = FakeLPSheet(parties=("BIG CUSTOMER (P) LTD",))
    assert rt.receive_return(data, sheet, r["id"], {}, "store", TODAY)["status"] == "party_not_in_list"
    sheet.fail = LocalPurchaseSheetError("The sheet refused the save: busy")
    with pytest.raises(rt.ReturnError, match="Nothing was written"):
        rt.receive_return(data, sheet, r["id"], {"party": "BIG CUSTOMER (P) LTD"}, "store", TODAY)
    sheet.fail = None
    got = rt.receive_return(data, sheet, r["id"], {}, "store", TODAY)            # not asked again
    assert got["status"] == "ok" and sheet.calls[-1][1]["party"] == "BIG CUSTOMER (P) LTD"


def test_replacement_send_again_from_the_list(data):
    """No answer from the sheet: the list's "Send again" sends the stored request (same id, items, date, client)."""
    sheet = FakePickSheet()
    base = {"order_number": "AEE/ORD/1", "request_id": rid(), "date": "2026-11-23", "note": "urgent",
            "items": [{"sku": "AE2", "was_sku": "AE1", "qty": 1.5, "unit_price": 12.5, "note": "right one"}]}
    sheet.fail = LocalPurchaseSheetError("Could not reach the PICKLIST sheet: timeout")
    with pytest.raises(rt.ReturnError, match="can't be written twice"):
        rt.save_replacement(data, sheet, base, "ramesh", TODAY)
    v = rt.list_replacements(data)[0]
    assert v["maybe_written"] and v["status"] == "failed"
    sheet.fail = None
    again = {"request_id": v["request_id"], "order_number": v["order_number"], "return_id": v["return_id"],
             "items": [{"sku": it["sku"], "was_sku": it["was_sku"], "qty": float(it["qty"]), "unit_price": it["unit_price"],
                        "note": it["note"]} for it in v["items"]],
             "date": v["rep_date"], "note": v["note"], "sheet_client": v["sheet_client"]}
    rep = rt.save_replacement(data, sheet, again, "store", TODAY)["replacement"]
    assert rep["id"] == v["id"] and rep["status"] == "sent" and not rep["maybe_written"]
    assert [c[0] for c in sheet.calls] == [base["request_id"], base["request_id"]]   # the same request both times
    assert len(rt.list_replacements(data)) == 1
