"""Live stock from the IMS tab (Closing Stock), and the item list imported only when it changed."""
from decimal import Decimal

import pytest

from app import stock_sync
from app.search import bulk_search, search_products

IMS = [["SKU CODE", "PART NO.", "REPL. NO.", "MODEL", "Max Level", "DESCRIPTION", "MAKE", "QUANTITY", "UOM", "LOCATION",
        "Available in %", "Closing Stock"],
       ["AE4582", "20Y-30-00014.KTSU", "", "", "1.5", "Track Roller", "KTSU", "3", "", "BH/13", "200", "12"],
       ["ae9960", "8E5600.KTSU", "", "", "", "Upper Roller", "KTSU", "0", "", "BH", "", "0"],
       ["AE11622", "M24X76", "", "", "", "Bolt", "Hesen", "", "", "", "", ""],
       ["", "", "", "", "", "", "", "", "", "", "", ""]]


@pytest.fixture
def products(db):
    for part, norm, sku in [("20Y-30-00014.KTSU", "20Y3000014KTSU", "AE4582"), ("8E5600.KTSU", "8E5600KTSU", "AE9960"),
                            ("M24X76", "M24X76", "AE11622"), ("NO-STOCK-ROW", "NOSTOCKROW", "AE1")]:
        db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                   "VALUES (%s, %s, %s, 'x', '{}', 'x')", (part, norm, sku))
    db.commit()
    return db


def test_parse_and_sync_stock(products):
    assert stock_sync.parse_stock(IMS) == {"AE4582": Decimal("12"), "AE9960": Decimal("0"), "AE11622": None}
    res = stock_sync.sync_stock(products, rows=IMS)
    assert res["rows"] == 3
    st = stock_sync.status(products)["stock"]
    assert st["rows"] == 3 and st["last_ok_at"] and st["message"] == "3 SKUs"
    # replaced, never doubled
    stock_sync.sync_stock(products, rows=IMS[:2])
    assert stock_sync.stock_for(products, ["AE4582", "AE9960"]) == {"AE4582": Decimal("12")}


def test_search_results_carry_the_stock(products):
    stock_sync.sync_stock(products, rows=IMS)
    r = search_products(products, "AE4582")
    assert r["results"][0]["stock"] == 12
    lines = bulk_search(products, [{"query": "AE9960"}, {"query": "M24X76"}, {"query": "NO-STOCK-ROW"}])
    assert lines[0]["results"][0]["stock"] == 0              # out of stock
    assert lines[1]["results"][0]["stock"] is None           # blank in the IMS tab
    assert lines[2]["results"][0].get("stock") is None       # not in the IMS tab at all


def test_bad_ims_tab_keeps_the_old_stock(products):
    stock_sync.sync_stock(products, rows=IMS)
    with pytest.raises(RuntimeError, match="Closing Stock"):
        stock_sync.sync_stock(products, rows=[["SKU CODE", "Something else"], ["AE4582", "1"]])
    assert stock_sync.stock_for(products, ["AE4582"]) == {"AE4582": Decimal("12")}   # nothing lost
    assert "Not updated" in stock_sync.status(products)["stock"]["message"]


def test_cut_off_ims_read_never_wipes_the_stock(products):
    """A read with far fewer SKUs than last time (a Google glitch) is refused; the previous stock stays."""
    full = [IMS[0]] + [[f"AE{i}", "", "", "", "", "", "", "", "", "", "", str(i)] for i in range(1, 201)]
    assert stock_sync.sync_stock(products, rows=full)["rows"] == 200
    with pytest.raises(RuntimeError, match="looks incomplete"):
        stock_sync.sync_stock(products, rows=full[:51])                     # 50 of 200 SKUs
    assert len(stock_sync.stock_for(products, [f"AE{i}" for i in range(1, 201)])) == 200
    assert stock_sync.sync_stock(products, rows=full[:191])["rows"] == 190  # a few really removed: accepted


def test_cut_off_item_list_never_switches_off_products(db):
    """Importing far fewer products than are in use is refused: nothing is deactivated."""
    from app.sheet_import import SheetFormatError, run_import
    from tests.test_import_db import HEAD, SETTINGS
    full = [HEAD] + [[f"AE{i}", f"P-{i}", "Thing", "Nos", "BH"] for i in range(1, 201)]
    assert run_import(db, full, settings=SETTINGS)["inserted"] == 200
    with pytest.raises(SheetFormatError, match="looks incomplete"):
        run_import(db, full[:41], settings=SETTINGS)                          # 40 of 200 products
    assert db.execute("SELECT count(*) AS n FROM products WHERE is_active").fetchone()["n"] == 200
    assert run_import(db, full[:186], settings=SETTINGS)["deactivated"] == 15  # 15 really removed: fine


def test_failed_item_list_read_is_shown(products, monkeypatch):
    from app import sheet_import

    def boom(settings=None):
        raise RuntimeError("Google said no")
    monkeypatch.setattr(sheet_import, "fetch_sheet_rows", boom)
    with pytest.raises(RuntimeError):
        stock_sync.sync_products(products)
    assert stock_sync.status(products)["products"]["message"] == "Not imported: Google said no"
    assert products.execute("SELECT count(*) AS n FROM products WHERE is_active").fetchone()["n"] == 4


def test_item_list_imported_only_when_changed(products, monkeypatch):
    from app import sheet_import
    from tests.test_import_db import HEAD, SETTINGS
    sheet = [HEAD, ["AE7", "P-7", "Pin", "Nos", "BH"]]
    calls = []
    monkeypatch.setattr(sheet_import, "fetch_sheet_rows", lambda settings=None: sheet)
    real = sheet_import.run_import
    monkeypatch.setattr(sheet_import, "run_import", lambda conn, rows, source="x": calls.append(source) or real(
        conn, rows, source=source, settings=SETTINGS))
    assert stock_sync.sync_products(products)["changed"] is True
    assert stock_sync.sync_products(products) == {"changed": False}          # same sheet: nothing imported
    assert len(calls) == 1
    sheet.append(["AE8", "P-8", "Pin 2", "Nos", "BH"])
    assert stock_sync.sync_products(products)["changed"] is True and len(calls) == 2
    assert stock_sync.sync_products(products, force=True)["changed"] is True  # "Refresh now" always imports
