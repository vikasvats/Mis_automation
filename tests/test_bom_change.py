"""New / changed BOMs made on the platform: saved by staff, pasted into the BOM sheet, "in the sheet" after an upload."""
import contextlib
import io

import openpyxl
import pytest

from app import bom, bom_change as bc
from tests.test_bom import RAW_HEAD, ROWS, items, product  # noqa: F401  (items = the fixture)


def book(raw_rows, fg=(), rm=()):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "FG"
    ws.append(["Item Name", "SKU", "Part No.", "Description"])
    for s in fg:
        ws.append(["name", s])
    ws = wb.create_sheet("Raw Material")
    ws.append(["Item Name", "SKU", "Current Price", "Unit"])
    for s in rm:
        ws.append(["name", s, None, "Nos"])
    ws = wb.create_sheet("Raw")
    ws.append(RAW_HEAD)
    for r in raw_rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def db2(items):  # noqa: F811
    product(items, "AE900", "PC-210.Track Group.NEW", "Track Group", "DCF")
    product(items, "AE12480", "G31841137.KIT", "Filter Kit")
    items.commit()
    bom.import_xlsx(items, book(ROWS, fg=["AE11322"], rm=["AE2511", "AE3590"]), "admin", "a.xlsx")
    return items


def upload(db, rows):
    return bom.import_xlsx(db, book(rows, fg=["AE11322"], rm=["AE2511", "AE3590"]), "admin", "b.xlsx")


def test_new_bom_waits_for_the_sheet_then_counts(db2):
    c = bc.save(db2, {"parent_sku": "ae900", "lines": [{"sku": "AE2511", "qty": 2}, {"sku": "ae703", "qty": "0.5", "unit": "Set"}],
                      "note": "first one"}, "ramesh")
    assert (c["kind"], c["status"], c["created_by"]) == ("new", "waiting", "ramesh")
    st = c["steps"]
    assert st["fg"] == {"sku": "AE900", "name": "PC-210.Track Group.NEW", "there": False}
    assert [(x["sku"], x["there"]) for x in st["rm"]] == [("AE2511", True), ("AE703", False)]
    assert st["delete_rows"] == [] and st["rm_tsv"] == "AE703\t\tSet"
    assert st["raw_tsv"].split("\n") == ["PC-210.Track Group.NEW\tAE900\t07155-00820\tAE2511\tNos\t2",
                                         "PC-210.Track Group.NEW\tAE900\t1903523\tAE703\tSet\t0.5"]
    # Make kit only from the sheet: not a BOM product yet
    assert "AE900" not in bom.parent_skus(db2)
    # the sheet without it: still waiting
    assert upload(db2, ROWS)["changes_in_sheet"] == 0
    # the rows pasted (the sheet's own unit / name columns may differ: SKUs and quantities count)
    pasted = [r.split("\t") for r in st["raw_tsv"].split("\n")]
    rows = ROWS + [r[:5] + [float(r[5])] for r in pasted]
    assert upload(db2, rows)["changes_in_sheet"] == 1
    got = bc.listing(db2)["changes"][0]
    assert (got["status"], got["closed_by"]) == ("in_sheet", "admin")
    assert [h["action"] for h in got["history"]] == ["created", "in the sheet"]
    assert "AE900" in bom.parent_skus(db2)


def test_change_a_sheet_bom(db2):
    with pytest.raises(bc.ChangeError, match="nothing to change"):
        bc.save(db2, {"parent_sku": "AE11322", "lines": [{"sku": "AE2511", "qty": 2}, {"sku": "AE3590", "qty": 1}]}, "x")
    c = bc.save(db2, {"parent_sku": "AE11322", "lines": [{"sku": "AE2511", "qty": 3}, {"sku": "AE703", "qty": 1}]}, "ramesh")
    assert (c["kind"], c["steps"]["delete_rows"], c["steps"]["fg"]["there"]) == ("change", ["2–3"], True)
    assert {(d["sku"], d["what"]) for d in c["diff"]} == {("AE2511", "quantity"), ("AE703", "added"), ("AE3590", "removed")}
    # saving again changes the same one: one waiting change per BOM product
    c2 = bc.save(db2, {"parent_sku": "AE11322", "lines": [{"sku": "AE2511", "qty": 4}]}, "suresh")
    assert c2["id"] == c["id"] and c2["updated_by"] == "suresh"
    assert [h["action"] for h in c2["history"]] == ["created", "changed"]
    assert bc.waiting_by_parent(db2)["AE11322"]["by"] == "suresh"
    # the sheet still has the old rows -> waiting; old rows replaced -> in the sheet
    assert upload(db2, ROWS)["changes_in_sheet"] == 0
    new = [["D85ESS.TT KIT.ITR", "AE11322", "07155-00820", "AE2511", "Nos", 4, None, None]] + ROWS[2:]
    assert upload(db2, new)["changes_in_sheet"] == 1


def test_fix_a_sheet_bom_with_no_parent_sku(db2):
    c = bc.save(db2, {"parent_sku": "AE12480", "sheet_key": "name:g31841137",     # as the page sends it (any case)
                      "lines": [{"sku": "AE10023", "qty": 2}, {"sku": "AE703", "qty": 1}]}, "ramesh")
    assert (c["kind"], c["steps"]["delete_rows"]) == ("change", ["4–6"])
    assert any(d["what"] == "not clear in the sheet" for d in c["diff"])


def test_checks(db2):
    bad = [({"parent_sku": "AE999", "lines": [{"sku": "AE2511", "qty": 1}]}, "not in the ITEM LIST"),
           ({"parent_sku": "AE900", "lines": []}, "at least one"),
           ({"parent_sku": "AE900", "lines": [{"sku": "ZZ1", "qty": 1}]}, "not in the ITEM LIST"),
           ({"parent_sku": "AE900", "lines": [{"sku": "AE900", "qty": 1}]}, "itself"),
           ({"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 1}, {"sku": "ae703", "qty": 2}]}, "twice"),
           ({"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 0}]}, "more than 0"),
           ({"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": "0.0001"}]}, "3 decimals"),
           ({"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": "abc"}]}, "not a quantity"),
           ({"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 1}], "sheet_key": "name:G31841137X"}, "not in the sheet"),
           ({"parent_sku": "AE11322", "lines": [{"sku": "AE703", "qty": 1}], "sheet_key": "name:G31841137"}, "its own BOM")]
    for body, msg in bad:
        with pytest.raises(bc.ChangeError, match=msg):
            bc.save(db2, body, "x")
    # a loop: AE900 made with AE703, then AE703 made with AE900
    bc.save(db2, {"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 1}]}, "x")
    with pytest.raises(bc.ChangeError, match="itself made with"):
        bc.save(db2, {"parent_sku": "AE703", "lines": [{"sku": "AE900", "qty": 1}]}, "x")


def test_api(db2, monkeypatch):
    import app.db
    from fastapi.testclient import TestClient

    from app import api
    monkeypatch.setattr(app.db, "connect", lambda: contextlib.nullcontext(db2))
    monkeypatch.setattr(api, "connect", lambda: contextlib.nullcontext(db2))
    c = TestClient(api.app)
    r = c.post("/bom/changes", json={"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 2.5}]})
    assert r.status_code == 200 and r.json()["children"][0]["qty"] == 2.5
    assert c.post("/bom/changes", json={"parent_sku": "AE900", "lines": [{"sku": "NOPE", "qty": 1}]}).status_code == 422
    d = c.get("/bom/changes").json()
    assert d["waiting"] == 1 and d["changes"][0]["parent_sku"] == "AE900"
    assert c.get("/bom").json()["waiting"]["AE900"]["kind"] == "new"
    cid = r.json()["id"]
    assert c.post(f"/bom/changes/{cid}/cancel").status_code == 200
    assert c.post(f"/bom/changes/{cid}/cancel").status_code == 409
    assert c.get("/bom/changes").json()["changes"][0]["status"] == "cancelled"


def test_old_rows_of_a_bom_with_no_sku_must_go_too(db2):
    c = bc.save(db2, {"parent_sku": "AE12480", "sheet_key": "name:G31841137", "lines": [{"sku": "AE703", "qty": 1}]}, "x")
    new = [["G31841137.KIT", "AE12480", "1903523", "AE703", "Nos", 1, None, None]]
    assert upload(db2, ROWS + new)["changes_in_sheet"] == 0          # the old G31841137 rows are still there
    assert upload(db2, ROWS[:2] + new)["changes_in_sheet"] == 1      # deleted: done
    assert bc.describe(db2, c["id"])["status"] == "in_sheet"


def test_typed_in_the_sheet_meanwhile_is_to_delete_and_back_to_the_sheet_says_cancel(db2):
    c = bc.save(db2, {"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 2}]}, "x")
    # someone typed another AE900 BOM straight into the sheet (rows 7-8): pasting ours means deleting those first
    typed = [["PC-210.Track Group.NEW", "AE900", "07155-00820", "AE2511", "Nos", 1, None, None]] * 2
    upload(db2, ROWS + typed)
    d = bc.describe(db2, c["id"])
    assert d["status"] == "waiting" and d["steps"]["delete_rows"] == ["7–8"]
    # the sheet's BOM of AE11322, changed here, then set back to what the sheet has: cancel it instead
    bc.save(db2, {"parent_sku": "AE11322", "lines": [{"sku": "AE2511", "qty": 5}]}, "x")
    with pytest.raises(bc.ChangeError, match="Cancel this change"):
        bc.save(db2, {"parent_sku": "AE11322", "lines": [{"sku": "AE2511", "qty": 2}, {"sku": "AE3590", "qty": 1}]}, "x")
