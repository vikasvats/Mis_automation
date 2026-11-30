"""Make kit (BOM page): children Out in In/Out (Manual)1 with "BOM" in J, then the parent In in In/Out (Form),
through the PICKLIST script (action "kit"). Staff may take another make of a child."""
import contextlib
import uuid

import pytest

from app import bom, bom_kit, stock_sync
from app.local_purchase_sheet import LocalPurchaseSheetError
from app.picklist_save import clear_options_cache
from app.picklist_sheet import KitSheetNoAnswer
from tests.test_bom import product, xlsx


class FakeSheet:
    def __init__(self, features=("kit", "unkit"), clients=None):
        self.features, self.clients, self.saved, self.calls = list(features), clients, {}, []
        self.fail = None

    def options(self):
        return {"customer_reqs": ["REGULAR"], "clients": self.clients, "k_checked": True, "features": self.features}

    def save_kit(self, rid, kit, check_only=False, apart=False):
        self.calls.append((rid, kit, check_only))
        self.apart = apart
        if self.fail:
            raise self.fail
        if check_only:
            return {"status": "ok", "check_only": True, "out_first_row": 100, "out_rows": len(kit["children"]), "in_row": 50}
        if rid not in self.saved:
            self.saved[rid] = {"status": "ok", "out_first_row": 100 + 10 * len(self.saved), "out_rows": len(kit["children"]),
                               "in_row": 50 + len(self.saved)}
        return self.saved[rid]


@pytest.fixture(autouse=True)
def _fresh_options():
    clear_options_cache()
    yield
    clear_options_cache()


@pytest.fixture
def kit_db(db):
    product(db, "AE2853", "KM959/39L.Track Shoe Assy.DCF.510MM.12MM", "Track Shoe Assy", "DCF")
    product(db, "AE2024", "KM959/39L.Track Link Assy.DCF", "Track Link Assy", "DCF")
    product(db, "AE3396", "14X-32-11110.12MM", "Track Shoe-510Mm", "MTW")
    product(db, "AE3397", "14X-32-11110.14MM", "Track Shoe-510Mm", "MTW")     # another size: NOT another make
    product(db, "AE11566", "M20X60.TSB", "Track Bolt+Nut", "Chidiya")
    product(db, "AE12308", "M20X60.TSB.LJ", "Track Shoe Bolt+Nut", "LJ")      # the same bolt, make LJ
    product(db, "AE11565", "M20X60 MM", "Bolt", "UNB")                        # another bolt
    product(db, "AE9000", "OTHER-1", "Something", "X")
    db.commit()
    rows = [["KM959 Track Shoe Assy", "AE2853", "KM959/39L.Track Link Assy.DCF", "AE2024", "Nos", 1, None, 0],
            ["KM959 Track Shoe Assy", "AE2853", "14X-32-11110.12MM", "AE3396", "Nos", 39, None, 0],
            ["KM959 Track Shoe Assy", "AE2853", "M20X60.TSB", "AE11566", "Nos", 156, None, 0]]
    bom.import_xlsx(db, xlsx(rows), "admin", "b.xlsx")
    stock_sync.sync_stock(db, rows=[["SKU CODE", "Closing Stock"], ["AE2853", "1"], ["AE2024", "5"], ["AE3396", "100"],
                                    ["AE11566", "200"], ["AE12308", "1000"], ["AE3397", "9"], ["AE9000", "1000"]])
    return db


def body(**kw):
    b = {"request_id": str(uuid.uuid4()), "parent_sku": "AE2853", "quantity": 2, "party": "", "po_number": "",
         "children": [{"bom_sku": "AE2024", "sku": ""}, {"bom_sku": "AE3396", "sku": ""}, {"bom_sku": "AE11566", "sku": ""}]}
    b.update(kw)
    return b


def test_part_base_keeps_sizes_and_drops_the_make():
    assert bom_kit.part_base("M20X60.TSB.LJ", "LJ", "Track Shoe Bolt+Nut") == bom_kit.part_base("M20X60.TSB", "Chidiya", "Bolt")
    assert bom_kit.part_base("6742-01-4540.Filter.Sure", "Sure", "Filter") == bom_kit.part_base("6742-01-4540.Donaldson", "Donaldson", "Oil Filter")
    assert bom_kit.part_base("14X-32-11110.12MM", "MTW", "Shoe 12MM") != bom_kit.part_base("14X-32-11110.14MM", "MTW", "Shoe 14MM")
    assert bom_kit.part_base("M20X60 MM", "UNB", "Bolt") != bom_kit.part_base("M20X60.TSB", "Chidiya", "Bolt")
    # a short size is not enough: a plain M24 washer is not the "M24" spring washer, a Nylock nut not a hex nut
    assert bom_kit.part_base("M24.Washer.Unbraco", "Unbraco", "Washer") != bom_kit.part_base("M24", "UNB", "Spring Washer")
    assert bom_kit.part_base("M20-NUT.NYLOCK.Unbraco", "Unbraco", "Nut-Nylock") != bom_kit.part_base("M20-NUT", "UNB", "Nut / Hex Nut")
    assert bom_kit.part_base("M20.Washer.UNB", "UNB", "Plain Washer") == bom_kit.part_base("M20.Washer.CTP", "CTP", "Plain Washer")


def test_plan_shows_need_stock_and_other_makes(kit_db):
    pl = bom_kit.plan(kit_db, "ae2853", 2)
    assert pl["ok"] and pl["parent"]["stock"] == 1
    by = {c["sku"]: c for c in pl["children"]}
    assert [(c["sku"], c["per_kit"], c["need"], c["stock"], c["short"]) for c in pl["children"]] == [
        ("AE2024", 1, 2, 5, 0), ("AE3396", 39, 78, 100, 0), ("AE11566", 156, 312, 200, 112)]
    assert [a["sku"] for a in by["AE11566"]["alternatives"]] == ["AE12308"]      # not AE11565 (another bolt)
    assert by["AE3396"]["alternatives"] == []                                   # 14MM is another size
    with pytest.raises(bom_kit.KitError, match="not a BOM parent"):
        bom_kit.plan(kit_db, "AE3396")


def test_short_stock_is_not_saved_but_another_make_is(kit_db):
    sheet = FakeSheet()
    with pytest.raises(bom_kit.KitError, match="Not enough stock.*AE11566 needs 312, has 200"):
        bom_kit.make(kit_db, sheet, body(), "staff")
    assert sheet.calls == []
    b = body(children=[{"bom_sku": "AE2024"}, {"bom_sku": "AE3396"}, {"bom_sku": "AE11566", "sku": "AE12308"}],
             party="Internal Stock", po_number="5800013084")
    r = bom_kit.make(kit_db, sheet, b, "staff")
    assert r["status"] == "ok" and r["kit"]["status"] == "sent" and r["kit"]["out_first_row"] == 100 and r["kit"]["in_row"] == 50
    rid, kit, _ = sheet.calls[-1]
    assert kit == {"parent_sku": "AE2853", "quantity": 2.0, "date": kit["date"], "party": "Internal Stock",
                   "po_number": "5800013084", "children": [{"sku": "AE2024", "quantity": 2}, {"sku": "AE3396", "quantity": 78},
                                                           {"sku": "AE12308", "quantity": 312}]}
    ch = {c["bom_sku"]: c for c in r["kit"]["children"]}
    assert ch["AE11566"]["sku"] == "AE12308" and ch["AE11566"]["other_make"] and ch["AE11566"]["same_part"]
    assert not ch["AE2024"]["other_make"]
    # the same request again: saved once, the same answer
    again = bom_kit.make(kit_db, sheet, b, "staff")
    assert again["already"] and kit_db.execute("SELECT count(*) AS n FROM bom_kits").fetchone()["n"] == 1
    # the same id for a different kit: refused, the page makes a new id
    with pytest.raises(bom_kit.RequestReused):
        bom_kit.make(kit_db, sheet, {**b, "quantity": 1}, "staff")


def test_kits_made_since_the_last_stock_read_count(kit_db):
    sheet = FakeSheet()
    b = body(children=[{"bom_sku": "AE2024"}, {"bom_sku": "AE3396"}, {"bom_sku": "AE11566", "sku": "AE12308"}])
    bom_kit.make(kit_db, sheet, b, "staff")                                     # 2 kits: AE2024 5 -> 3, AE3396 100 -> 22
    pl = bom_kit.plan(kit_db, "AE2853", 1)
    by = {c["sku"]: c for c in pl["children"]}
    assert by["AE2024"]["stock"] == 3 and by["AE3396"]["stock"] == 22 and pl["parent"]["stock"] == 3
    with pytest.raises(bom_kit.KitError, match="AE3396 needs 78, has 22"):
        bom_kit.make(kit_db, sheet, {**b, "request_id": str(uuid.uuid4())}, "staff")
    # a stock read made well after the kit has it: nothing is taken off twice
    kit_db.execute("UPDATE bom_kits SET sent_at = sent_at - interval '5 minutes'")
    kit_db.commit()
    stock_sync.sync_stock(kit_db, rows=[["SKU CODE", "Closing Stock"], ["AE2853", "3"], ["AE2024", "3"], ["AE3396", "22"]])
    assert {c["sku"]: c["stock"] for c in bom_kit.plan(kit_db, "AE2853")["children"]}["AE2024"] == 3


def test_any_item_list_sku_may_be_typed_and_bad_input_is_refused(kit_db):
    sheet = FakeSheet()
    typed = body(quantity=1, children=[{"bom_sku": "AE2024", "sku": "AE9000"}, {"bom_sku": "AE3396"}, {"bom_sku": "AE11566"}])
    r = bom_kit.make(kit_db, sheet, typed, "staff")
    c = r["kit"]["children"][0]
    assert c["sku"] == "AE9000" and c["other_make"] and not c["same_part"]
    for bad, msg in [(body(quantity=1.5), "whole number"), (body(quantity=0), "whole number"),
                     (body(children=[{"bom_sku": "AE2024", "sku": "NOPE"}]), "not in the ITEM LIST"),
                     (body(children=[{"bom_sku": "AE2024", "sku": "AE2853"}]), "its own child"),
                     (body(children=[{"bom_sku": "AE9000"}]), "not a child item"),
                     (body(date="2020-01-01"), "within the last month"), (body(request_id="x"), "request id")]:
        with pytest.raises(bom_kit.KitError, match=msg):
            bom_kit.make(kit_db, sheet, bad, "staff")


def test_bom_to_fix_or_old_script_is_not_made(kit_db):
    with pytest.raises(bom_kit.KitError, match="must be updated"):
        bom_kit.make(kit_db, FakeSheet(features=()), body(quantity=1), "staff")
    rows = [["Kit", "AE2853", "X-1", "#N/A", "Nos", 1, None, 0]]
    bom.import_xlsx(kit_db, xlsx(rows), "admin", "b.xlsx")
    assert not bom_kit.plan(kit_db, "AE2853")["ok"]
    with pytest.raises(bom_kit.KitError, match="must be fixed in the Kitting sheet"):
        bom_kit.make(kit_db, FakeSheet(), body(quantity=1, children=[]), "staff")


def lj_body(**kw):
    return body(children=LJ, **kw)


LJ = [{"bom_sku": "AE2024"}, {"bom_sku": "AE3396"}, {"bom_sku": "AE11566", "sku": "AE12308"}]


def test_party_must_be_in_column_k_and_failures_are_kept(kit_db):
    sheet = FakeSheet(clients=["Internal Stock", "CALIBER MINING AND LOGISTICS LTD"])
    stock_sync.sync_stock(kit_db, rows=[["SKU CODE", "Closing Stock"], ["AE2024", "50"], ["AE3396", "5000"], ["AE12308", "9000"]])

    def body(**kw):   # the LJ bolts: enough stock for every kit of this test
        return lj_body(**kw)
    b = body(quantity=1, party="caliber mining and logistics ltd")
    assert bom_kit.make(kit_db, sheet, b, "staff")["kit"]["party"] == "CALIBER MINING AND LOGISTICS LTD"   # the list's spelling
    no = bom_kit.make(kit_db, sheet, body(quantity=1, party="Someone New"), "staff")
    assert no["status"] == "client_not_in_list" and "Internal Stock" in no["clients"]
    sheet.fail = KitSheetNoAnswer("timeout")
    b2 = body(quantity=1)
    with pytest.raises(bom_kit.KitError, match="may or may not be written"):
        bom_kit.make(kit_db, sheet, b2, "staff")
    assert kit_db.execute("SELECT status FROM bom_kits WHERE request_id = %s", (b2["request_id"],)).fetchone()["status"] == "failed"
    with pytest.raises(bom_kit.RequestReused):           # changed after a lost answer: not saved blindly
        bom_kit.make(kit_db, sheet, {**b2, "quantity": 2}, "staff")
    sheet.fail = None
    assert bom_kit.make(kit_db, sheet, b2, "staff")["kit"]["status"] == "sent"   # the same retry is fine
    sheet.fail = LocalPurchaseSheetError("Unknown action.")
    with pytest.raises(bom_kit.KitError, match="must be updated"):
        bom_kit.make(kit_db, sheet, body(quantity=1), "staff")
    assert [k["status"] for k in bom_kit.recent(kit_db)][:2] == ["failed", "sent"]


def test_kit_api(kit_db, monkeypatch):
    import app.db
    from fastapi.testclient import TestClient

    from app import api, picklist_sheet
    monkeypatch.setattr(app.db, "connect", lambda: contextlib.nullcontext(kit_db))
    monkeypatch.setattr(api, "connect", lambda: contextlib.nullcontext(kit_db))
    sheet = FakeSheet()
    monkeypatch.setattr(picklist_sheet, "get_picklist_sheet", lambda: sheet)
    monkeypatch.setattr(api, "_refresh_after_save", lambda: None)
    c = TestClient(api.app)
    pl = c.get("/bom/kit/plan", params={"sku": "AE2853", "qty": 1}).json()
    assert pl["ok"] and pl["children"][2]["alternatives"][0]["sku"] == "AE12308"
    assert c.get("/bom/kit/plan", params={"sku": "AE3396"}).status_code == 422
    r = c.post("/bom/kit", json=body(quantity=1))
    assert r.status_code == 200 and r.json()["kit"]["status"] == "sent"
    assert c.post("/bom/kit", json=body(quantity=5)).status_code == 422          # short of stock
    assert c.get("/bom/kits").json()["kits"][0]["parent_sku"] == "AE2853"


def test_party_names(kit_db):
    """Column K takes any name (the sheet today): the names used in In/Out (most used first), then K's learned list."""
    from app.picklist_save import learn_k_list
    for i, p in enumerate(["Internal Stock", "MEGHA ENGG", "internal stock ", "Internal Stock"]):
        kit_db.execute("INSERT INTO stock_moves (source, sheet_row, sku, direction, party) VALUES ('manual', %s, 'AE1', 'out', %s)", (i + 2, p))
    kit_db.commit()
    learn_k_list(kit_db, ["ZETA LTD", "MEGHA ENGG"], "test")
    import time
    r = bom_kit.parties(kit_db, FakeSheet(clients=None))
    assert r == {"names": ["Internal Stock", "MEGHA ENGG", "ZETA LTD"], "strict": False}
    assert bom_kit.parties(kit_db, None)["names"][0] == "Internal Stock"
    clear_options_cache()
    strict = FakeSheet(clients=["A", "B"])
    first = bom_kit.parties(kit_db, strict)        # never waits for the script: the platform's names first ...
    assert first["strict"] is False and first["names"][0] == "Internal Stock"
    for _ in range(50):                             # ... the script is asked in the background
        if bom_kit.parties(kit_db, strict)["strict"]:
            break
        time.sleep(0.05)
    assert bom_kit.parties(kit_db, strict) == {"names": ["A", "B"], "strict": True}



def test_take_kit_apart(kit_db):
    """The parent Out, the children back In, all in In/Out (Manual)1 with REVERSE BOM (the user's answers, 2026-11-30).
    Only the parent needs stock; the makes of the last kit made here come preselected; stock counts it at once."""
    sheet = FakeSheet()
    made = bom_kit.make(kit_db, sheet, body(quantity=1, children=LJ), "staff")
    assert made["kit"]["kind"] == "make"
    clear_options_cache()                           # an old script (no "unkit"): nothing is taken apart
    with pytest.raises(bom_kit.KitError, match="must be updated"):
        bom_kit.make(kit_db, FakeSheet(features=("kit",)), body(quantity=1), "staff", kind="apart")
    pl = bom_kit.plan(kit_db, "AE2853")
    assert pl["parent"]["stock"] == 2 and pl["last_made"]["other_makes"] == {"AE11566": "AE12308"}
    with pytest.raises(bom_kit.KitError, match="AE2853 needs 3, has 2"):        # only the parent is checked
        bom_kit.make(kit_db, sheet, body(quantity=3), "staff", kind="apart")
    b = body(quantity=2, children=LJ, po_number="ignored", party="Internal Stock")
    r = bom_kit.make(kit_db, sheet, b, "staff", kind="apart")
    assert sheet.apart is True and r["kit"]["kind"] == "apart" and r["kit"]["po_number"] == "REVERSE BOM"
    _, kit, _ = sheet.calls[-1]
    assert kit["parent_sku"] == "AE2853" and kit["quantity"] == 2.0 and kit["po_number"] == "REVERSE BOM"
    assert kit["children"] == [{"sku": "AE2024", "quantity": 2}, {"sku": "AE3396", "quantity": 78}, {"sku": "AE12308", "quantity": 312}]
    by = {c["sku"]: c["stock"] for c in bom_kit.plan(kit_db, "AE2853")["children"]}
    assert bom_kit.plan(kit_db, "AE2853")["parent"]["stock"] == 0                # 1 + 1 made - 2 taken apart
    assert by["AE2024"] == 6 and by["AE3396"] == 139                             # 5 - 1 + 2, 100 - 39 + 78
    # the same request for "make" is another thing: refused
    with pytest.raises(bom_kit.RequestReused):
        bom_kit.make(kit_db, sheet, b, "staff", kind="make")
    assert [k["kind"] for k in bom_kit.recent(kit_db)] == ["apart", "make"]


def test_stock_read_right_after_a_kit_is_not_counted_twice(kit_db):
    """After a save the platform reads the stock at once (it already has the kit): the kit must not be taken off again."""
    sheet = FakeSheet()
    bom_kit.make(kit_db, sheet, body(quantity=1, children=LJ), "staff")
    assert {c["sku"]: c["stock"] for c in bom_kit.plan(kit_db, "AE2853")["children"]}["AE2024"] == 4   # 5 - 1 (not read yet)
    stock_sync.sync_stock(kit_db, rows=[["SKU CODE", "Closing Stock"], ["AE2853", "2"], ["AE2024", "4"], ["AE3396", "61"]])
    pl = bom_kit.plan(kit_db, "AE2853")
    assert {c["sku"]: c["stock"] for c in pl["children"]}["AE2024"] == 4 and pl["parent"]["stock"] == 2


def test_kit_rows_are_not_sales_purchases_or_suppliers(kit_db):
    """BOM / REVERSE BOM rows (J or K, by the platform or by hand) only move stock: not a sale on the Accounts page,
    not a purchase, never "the last supplier" (30/11: K = "BOM" showed as a sale to the party "BOM")."""
    from datetime import date

    from app.accounts import _sales
    from app.dashboard import kit_row, suppliers
    from app.local_purchase import purchases
    d = date.today()
    rows = [(2, "AE2024", "Out", "BOM", "CALIBER MINING"), (3, "AE3396", "Out", "", "BOM"),
            (4, "AE2024", "In", "REVERSE BOM", "CALIBER MINING"), (5, "AE3396", "In", "REVERSE BOM", ""),
            (6, "AE2024", "Out", "5800013084", "CALIBER MINING"), (7, "AE3396", "In", "", "BOMBAY TRADERS")]
    for r, sku, dirn, ref, party in rows:
        kit_db.execute("""INSERT INTO stock_moves (source, sheet_row, sku, direction, move_date, qty, ref, party, invoice_no)
                          VALUES ('manual', %s, %s, %s, %s, 2, %s, %s, '')""", (r, sku, dirn, d, ref, party))
    kit_db.commit()
    assert kit_row("BOM") and kit_row("reverse bom") and kit_row("", "BOM") and not kit_row("", "BOMBAY TRADERS")
    assert [g["po"] for g in _sales(kit_db, d)] == ["5800013084"]                      # only the real dispatch
    assert [g["party"] for g in purchases(kit_db, "", 30)] == ["BOMBAY TRADERS"]      # only the real purchase
    assert [s["party"] for s in suppliers(kit_db, ["AE2024", "AE3396"]).get("AE3396", [])] == ["BOMBAY TRADERS"]
    assert "AE2024" not in suppliers(kit_db, ["AE2024"])
