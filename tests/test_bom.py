"""BOM page: the Raw tab of the AEE BOM / Full Kitting sheet (uploaded as .xlsx) -> BOM parents and their child items."""
import contextlib
import io

import openpyxl
import pytest

from app import bom, stock_sync

RAW_HEAD = ["Used In FG", "FG Code", "Item Name", "Item Code", "Unit", "Quantity", "Cost Per Unit", "Total Cost"]


def xlsx(raw_rows, tab="Raw"):
    wb = openpyxl.Workbook()
    wb.active.title = "FG"
    ws = wb.create_sheet(tab)
    ws.append(RAW_HEAD)
    for r in raw_rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def product(db, sku, part, desc="Thing", make="ITR"):
    from app.utils import normalize_part_number
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) VALUES (%s, %s, %s, %s, %s, 'x')",
               (part, normalize_part_number(part), sku, desc, '{"MAKE": "%s", "LOCATION": "12-1"}' % make))


@pytest.fixture
def items(db):
    product(db, "AE11322", "D85ESS.TT KIT.ITR", "Track Adjusting Seal Kit")
    product(db, "AE2511", "07155-00820", "Ring")
    product(db, "AE3590", "150-30-13442", "Seal")
    product(db, "AE10023", "6742-01-4540.Donaldson", "Oil Filter", "Donaldson")
    product(db, "AE12475", "6742-01-4540.Filter.Sure", "Filter", "Sure")
    product(db, "AE703", "1903523", "Track Bush", "DTR")
    db.commit()
    stock_sync.sync_stock(db, rows=[["SKU CODE", "Closing Stock"], ["AE11322", "3"], ["AE2511", "9"], ["AE3590", "2"], ["AE703", "5"]])
    return db


ROWS = [
    ["D85ESS.TT KIT.ITR", "AE11322", "07155-00820", "AE2511", "Nos", 2, 155.36, 310.72],
    ["D85ESS.TT KIT.ITR", "AE11322", "150-30-13442", "AE3590", "Nos", 1, None, 0],
    ["G31841137", "#N/A", "6742-01-4540", "#N/A", "#N/A", 2, "#N/A", "#N/A"],     # no parent SKU; child in 2 makes
    ["G31841137", "#N/A", "1903523", "#N/A", "#N/A", 1, "#N/A", "#N/A"],          # one item has this part no.
    ["G31841137", "#N/A", "NOT-IN-LIST", "#N/A", "#N/A", "", "#N/A", "#N/A"],      # unknown, no qty
]


def test_import_and_parents(items):
    r = bom.import_xlsx(items, xlsx(ROWS), "admin", "AEE BOM.xlsx")
    assert (r["parents"], r["lines"]) == (2, 5)
    assert r["problems"] == 3   # 2 makes of 6742-01-4540 / unknown item + no qty / (the parent without SKU on each of its lines)
    ps = {p["name"]: p for p in bom.parents(items)}
    kit = ps["D85ESS.TT KIT.ITR"]
    assert kit["sku"] == "AE11322" and kit["stock"] == 3 and kit["problems"] == 0
    assert [(c["sku"], c["qty"], c["stock"], c["enough_for"]) for c in kit["children"]] == [("AE2511", 2, 9, 4), ("AE3590", 1, 2, 2)]
    assert kit["can_make"] == 2                       # AE3590 (2 in stock, 1 per kit) limits it
    g = ps["G31841137"]
    assert g["sku"] == "" and g["can_make"] is None
    c1, c2, c3 = g["children"]
    assert c1["sku"] == "" and [x["sku"] for x in c1["candidates"]] == ["AE10023", "AE12475"] and "not clear" in c1["problem"]
    assert c2["sku"] == "AE703" and c2["problem"].startswith("parent:") and "AE703 is the one item" in c2["note"]   # found, not guessed
    assert "NOT-IN-LIST is not in the ITEM LIST" in c3["problem"] and "no quantity" in c3["problem"]
    assert bom.parent_skus(items) == ["AE11322"]
    assert bom.last_import(items)["file_name"] == "AEE BOM.xlsx"


def test_products_view(items):
    bom.import_xlsx(items, xlsx(ROWS), "admin", "b.xlsx")
    allp = bom.products(items)
    assert allp["total"] == 6
    by = {p["sku"]: p for p in allp["products"]}
    assert by["AE11322"]["bom_children"] == 2 and by["AE2511"]["used_in"] == ["AE11322"] and by["AE703"]["used_in"] == ["G31841137"]
    assert [p["sku"] for p in bom.products(items, only="parents")["products"]] == ["AE11322"]
    assert {p["sku"] for p in bom.products(items, only="children")["products"]} == {"AE2511", "AE3590", "AE703"}
    assert [p["sku"] for p in bom.products(items, q="6742-01")["products"]] == ["AE10023", "AE12475"]


def test_new_upload_replaces_the_list(items):
    bom.import_xlsx(items, xlsx(ROWS), "admin", "a.xlsx")
    bom.import_xlsx(items, xlsx(ROWS[:1]), "admin", "b.xlsx")
    assert [(p["sku"], len(p["children"])) for p in bom.parents(items)] == [("AE11322", 1)]
    assert items.execute("SELECT count(*) AS n FROM bom_imports").fetchone()["n"] == 2   # each upload is kept as history


def test_bad_files(items):
    with pytest.raises(bom.BomError, match='no "Raw" tab'):
        bom.import_xlsx(items, xlsx(ROWS, tab="Something"), "admin", "x.xlsx")
    with pytest.raises(bom.BomError, match="not an Excel"):
        bom.import_xlsx(items, b"hello", "admin", "x.xlsx")
    with pytest.raises(bom.BomError, match="no BOM rows"):
        bom.import_xlsx(items, xlsx([]), "admin", "x.xlsx")
    assert bom.parents(items) == []            # nothing saved


def test_bom_api(items, monkeypatch):
    import app.db
    from fastapi.testclient import TestClient

    from app import api
    monkeypatch.setattr(app.db, "connect", lambda: contextlib.nullcontext(items))
    monkeypatch.setattr(api, "connect", lambda: contextlib.nullcontext(items))
    c = TestClient(api.app)
    up = c.post("/bom/import", files={"file": ("AEE BOM.xlsx", xlsx(ROWS), "application/octet-stream")})
    assert up.status_code == 200 and up.json()["parents"] == 2
    assert c.get("/bom/skus").json() == {"skus": ["AE11322"]}
    d = c.get("/bom").json()
    assert d["import"]["parents"] == 2 and len(d["parents"]) == 2
    assert c.get("/bom/products", params={"only": "parents"}).json()["products"][0]["sku"] == "AE11322"
    bad = c.post("/bom/import", files={"file": ("x.xlsx", b"nope", "application/octet-stream")})
    assert bad.status_code == 422 and "not an Excel" in bad.json()["detail"]
