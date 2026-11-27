"""Importing the item list into PostgreSQL: one product per SKU."""
import pytest

from app.config import Settings
from app.search import bulk_search, search_products
from app.sheet_import import run_import

SETTINGS = Settings(database_url=None, google_sheet_id=None, google_credentials_file=None,
                    col_part_number="PART NO.", col_description="DESCRIPTION", col_sku="SKU CODE", col_unit="UOM")
HEAD = ["SKU CODE", "PART NO.", "DESCRIPTION", "UOM", "LOCATION"]


def products(db):
    return {r["sku"]: r for r in db.execute(
        "SELECT id, sku, part_number, part_number_norm, is_active, extra FROM products ORDER BY id").fetchall()}


@pytest.fixture
def imported(db):
    rows = [HEAD,
            ["AE4705.HYD", "14553243.HD.New", "Tooth Point-HD-", "Nos", "HYD"],
            ["AE4705.DEL", "14553243.HD.New", "Tooth Point-HD-", "Nos", "BH"],   # same part, other location
            ["AE11837", "", "Cutting Edge", "Nos", "BH"],                          # no part number
            ["AE1", "9J5498.CTP", "Spring", "Nos", "1"]]
    summary = run_import(db, rows, source="test", settings=SETTINGS)
    return db, summary


def test_same_part_number_two_skus_and_blank_part_number_are_imported(imported):
    db, summary = imported
    assert summary["inserted"] == 4 and summary["errors"] == []
    p = products(db)
    assert p["AE4705.DEL"]["is_active"] and p["AE4705.DEL"]["extra"]["LOCATION"] == "BH"
    assert p["AE11837"]["part_number"] == "" and p["AE11837"]["part_number_norm"] == ""


def test_both_skus_are_found_by_part_number_and_by_sku(imported):
    db, _ = imported
    r = search_products(db, "14553243.HD.New")
    assert r["exact"] and {x["sku"] for x in r["results"]} == {"AE4705.HYD", "AE4705.DEL"}
    assert [x["sku"] for x in search_products(db, "AE4705.DEL")["results"]][:1] == ["AE4705.DEL"]
    line = bulk_search(db, [{"query": "14553243.HD.New"}])[0]
    assert line["status"] == "found" and len(line["results"]) == 2


def test_item_without_part_number_found_by_sku_and_description(imported):
    db, _ = imported
    r = search_products(db, "AE11837")
    assert r["exact"] and r["results"][0]["sku"] == "AE11837"
    assert any(x["sku"] == "AE11837" for x in search_products(db, "cutting edge")["results"])
    # a blank part number never makes a search "exact" by itself
    assert not search_products(db, "--")["exact"]


def test_reimport_keeps_ids_updates_and_switches_off(imported):
    db, _ = imported
    before = products(db)
    rows = [HEAD,
            ["AE4705.HYD", "14553243.HD.New", "Tooth Point-HD-", "Nos", "HYD"],
            ["AE4705.DEL", "14553243.HD.NEW2", "Tooth Point-HD-", "Nos", "BH"],   # part number changed
            ["AE11837", "", "Cutting Edge", "Nos", "BH"]]                         # AE1 removed from the sheet
    s = run_import(db, rows, source="test", settings=SETTINGS)
    after = products(db)
    assert (s["inserted"], s["updated"], s["skipped"], s["deactivated"]) == (0, 1, 2, 1)
    assert after["AE4705.DEL"]["id"] == before["AE4705.DEL"]["id"]           # same product, new part number
    assert after["AE4705.DEL"]["part_number"] == "14553243.HD.NEW2"
    assert not after["AE1"]["is_active"]
    # AE1 comes back: the same row is switched on again
    rows.append(["AE1", "9J5498.CTP", "Spring", "Nos", "1"])
    s = run_import(db, rows, source="test", settings=SETTINGS)
    assert s["updated"] == 1 and products(db)["AE1"]["is_active"] and products(db)["AE1"]["id"] == before["AE1"]["id"]


def test_duplicate_sku_in_sheet_first_row_wins(db):
    rows = [HEAD, ["AE12948", "JRA0231+JRA0232", "Roller", "Nos", "1"],
            ["AE12948", "331/42639", "Track Roller", "Nos", "2"]]
    s = run_import(db, rows, source="test", settings=SETTINGS)
    assert s["inserted"] == 1 and len(s["errors"]) == 1 and "Duplicate SKU" in s["errors"][0]["message"]
    assert products(db)["AE12948"]["part_number"] == "JRA0231+JRA0232"


def test_old_inactive_row_with_same_sku_is_reused(db):
    """Before this change a SKU could have an old inactive row and a new active one."""
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, row_hash, is_active) VALUES "
               "('100X170X1', '100X170X1', 'AE12078', 'Shim', 'x', false), "
               "('ID-100MM.SHIM', 'ID100MMSHIM', 'AE12078', 'Shim', 'y', true)")
    db.commit()
    active_id = db.execute("SELECT id FROM products WHERE is_active").fetchone()["id"]
    s = run_import(db, [HEAD, ["AE12078", "ID-100MM.SHIM.1MM", "Shim", "Nos", "1"]], source="test", settings=SETTINGS)
    rows = db.execute("SELECT id, is_active FROM products WHERE sku = 'AE12078' ORDER BY id").fetchall()
    assert s["updated"] == 1 and [r["id"] for r in rows if r["is_active"]] == [active_id]
