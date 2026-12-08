"""Costing (Quotation page): every purchase of an item, every year; the old registers' dates and money."""

from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from app import api, auth_web, costing
from app import import_history as ih


def test_old_register_dates_are_read_by_their_month():
    p = []
    # "-" is always day first
    assert ih.clean_date("05-03-2024", "D", p, "Mar-24") == date(2024, 3, 5)
    # "/" is written both ways: the Month column decides (an invoice is in its month or up to 2 months before)
    assert ih.clean_date("3/26/2024", "D", p, "Apr-24") == date(2024, 3, 26)       # only month first is a date
    assert ih.clean_date("2/4/2024", "D", p, "Apr-24") == date(2024, 4, 2)         # 2 Apr (in its month), not 4 Feb
    assert ih.clean_date("4/2/2024", "D", p, "Apr-24") == date(2024, 4, 2)         # day first, 4 Feb is 2 months before... both fit: its month wins
    assert p == []
    assert ih.clean_date("5/11/2023", "D", p, "Sep-23") is None                    # 5 Nov (after) or 11 May (4 months before)
    assert "could be 05 Nov 2023 or 11 May 2023" in p[0]
    # IMPORT IN: no Month column, the date received decides
    p = []
    assert ih.clean_date("01/15/2026", "D", p, None, date(2026, 1, 20)) == date(2026, 1, 15)
    assert ih.clean_date("07/01/2026", "D", p, None, date(2026, 1, 20)) == date(2026, 1, 7)   # not 1 July (after it came)
    assert ih.clean_date("10/09/2026", "D", p, None, date(2026, 9, 9)) == date(2026, 9, 10)   # neither fits: as written + noted
    assert len(p) == 1 and "after the date received" in p[0]
    assert ih.clean_date("01/15/2026", "D", [], None) is None                       # nothing to decide by: not guessed


def test_money_and_numbers_of_the_old_registers():
    p = []
    assert [ih.clean_currency(x, p) for x in ("USD", "$", "US$", "Euro", "sgd", "")] == ["USD", "USD", "USD", "EUR", "SGD", None]
    assert p == []
    assert ih.clean_currency("24", p) is None and "not a currency" in p[0]
    assert ih.clean_number("112.320'", "Unit Price", []) == Decimal("112.320")


def _product(db, sku, part, desc="Thing"):
    from app.utils import normalize_part_number
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) VALUES (%s, %s, %s, %s, %s, 'x')",
               (part, normalize_part_number(part), sku, desc, Jsonb({"MAKE": "ITR"})))


def _hist(db, source, row, **k):
    cols = {"source": source, "source_row": row, "raw": Jsonb({})} | k
    db.execute(f"INSERT INTO import_history ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})", list(cols.values()))


@pytest.fixture
def buys(db):
    db.execute("TRUNCATE past_stock_moves")
    _product(db, "AE1", "14X-15-05010", "Shim Kit")
    _product(db, "AE2", "1U3352RC")
    _product(db, "AE3", "1U3352RC")
    # imports: an old register row (no SKU, linked by part number), the FY 2025-26 file, the current IMPORT IN
    _hist(db, "FY2024-25 register", 5, sku="AE1", part_number="14X1505010", supplier="EUROPE TRACTOR", invoice_no="I-1",
          invoice_date=date(2024, 6, 1), month_label="Jun-24", currency="EUR", unit_price=30, factor=100, inr_unit=3000)
    _hist(db, "FY2025-26 IMPORT IN", 7, sku="AE1", sku_written="AE1", part_number="14X-15-05010", supplier="EUROPE TRACTOR",
          invoice_no="I-2", invoice_date=date(2025, 11, 3), received_date=date(2025, 12, 1), currency="EUR", unit_price=32.364,
          factor=124.68, inr_unit=4035.14, weight_kg=0.2)
    # the same part number on two items: stays "no SKU" under its part number
    _hist(db, "FY2023-24 register", 9, part_number="1U3352RC", supplier="HAIQI", invoice_no="H-1", month_label="Jan-24",
          invoice_date=date(2024, 12, 12), currency="USD", unit_price=7, factor=103, inr_unit=721,
          link_note="2 products have this part number: choose one")
    # local purchases: current In/Out (a supplier; a stock correction and a return are not purchases) and the FY 2025-26 file
    for row, (sku, party, ref, price, d) in enumerate([("AE1", "TAYAL BROTHERS", "", 4500, date(2026, 11, 20)),
                                                       ("AE1", "STOCK CORRECTION", "", 1, date(2026, 11, 21)),
                                                       ("AE1", "BIG CUSTOMER", "RETURN-AEE/ORD/1", 9, date(2026, 11, 22))], start=10):
        db.execute("""INSERT INTO stock_moves (source, sheet_row, sku, direction, move_date, qty, part_number, description,
                      make, ref, party, invoice_no, unit_price) VALUES ('manual', %s, %s, 'In', %s, 2, '', '', '', %s, %s, 'T-9', %s)""",
                   (row, sku, d, ref, party, price))
    db.execute("""INSERT INTO past_stock_moves (source, sheet_row, sku, direction, move_date, qty, party, unit_price)
                  VALUES ('FY2025-26 In/Out (Manual)1', 50, 'AE2', 'In', '2026-01-10', 4, 'ANAND MOTOR HOUSE', 650)""")
    db.commit()
    costing._cache.update(sig=None, items=None)
    return db


def test_latest_rate_and_history(buys):
    r = costing.search(buys, "AE1")
    it = r["items"][0]
    assert (r["total"], it["sku"], it["description"], it["n"]) == (1, "AE1", "Shim Kit", 3)   # not the correction / return
    assert (it["latest"]["kind"], it["latest"]["inr"], it["latest"]["fy"], it["latest"]["supplier"]) == ("local", 4500, "FY 2026-27", "TAYAL BROTHERS")
    assert it["prev_inr"] == 4035.14 and it["change_pct"] == pytest.approx(11.5, abs=0.1)
    h = costing.history(buys, "AE1")["purchases"]
    assert [(p["kind"], p["source"], p["date"]) for p in h] == [
        ("local", "In/Out (Manual)1", "2026-11-20"), ("import", "IMPORT IN (FY 2025-26 file)", "2025-11-03"),
        ("import", "Import register FY24-25", "2024-06-01")]
    assert (h[1]["price"], h[1]["currency"], h[1]["factor"], h[1]["inr"], h[1]["received"]) == (32.364, "EUR", 124.68, 4035.14, "2025-12-01")
    assert costing.history(buys, "NOPE")["item"] is None


def test_no_sku_rows_stay_under_their_part_number(buys):
    r = costing.search(buys, "1u3352rc")
    pn = next(i for i in r["items"] if i["no_sku"])
    assert (pn["key"], pn["same_part_skus"], pn["link_note"]) == ("PN:1U3352RC", ["AE2", "AE3"], "2 products have this part number: choose one")
    # 12/12/2024 written in the month "Jan-24": placed by its month, and said so
    assert pn["latest"]["date"] == "2024-01-31" and "after its month" in pn["latest"]["note"]
    assert costing.search(buys, "14X1505010")["items"][0]["sku"] == "AE1"            # part number without dashes
    assert costing.search(buys, "anand motor")["items"][0]["sku"] == "AE2"           # by supplier (FY 2025-26 local)


def test_sort_filter_and_sources(buys):
    assert [i["key"] for i in costing.search(buys, sort="sku")["items"]] == ["AE1", "AE2", "PN:1U3352RC"]
    assert [i["key"] for i in costing.search(buys)["items"]] == ["AE1", "AE2", "PN:1U3352RC"]       # newest first
    assert [i["key"] for i in costing.search(buys, kind="import")["items"]] == ["PN:1U3352RC"]
    src = {s["source"]: s["rows"] for s in costing.sources(buys)}
    assert src == {"Import register FY23-24": 1, "Import register FY24-25": 1, "IMPORT IN (FY 2025-26 file)": 1,
                   "In/Out (FY 2025-26 file)": 1, "In/Out (Manual)1": 1}


IMPORT_HEAD = ["Timestamp", "SKU", "In/Out", "Date", "Quantity", "Invoice Date", "Invoice No.", "Part No.", "Repl No.",
               "Description", "Make", "Location", "Party Name", "Unit Price", "Currency", "INR-RS", "FACTOR", "BOE NO.", "WEIGHT"]


def _imp(sku, price):
    return ["", sku, "In", "09/04/2026", "20", "04/02/2026", "P00292", "P-" + sku, "", "Thing", "CTP", "D", "COSTEX",
            str(price), "USD", str(price * 126), "126", "1", "0.5"]


def test_current_import_in_copy_follows_the_stock_refresh(db):
    _product(db, "AE1", "P-AE1")
    db.commit()
    ih._current_sig = None
    table = [IMPORT_HEAD] + [_imp("AE1", 2 + i) for i in range(30)]
    assert ih.refresh_current(db, table) == 30
    assert ih.refresh_current(db, table) is None                         # unchanged tab: nothing done
    assert ih.refresh_current(db, [IMPORT_HEAD] + [_imp("AE1", 9)] * 10) is None   # a half-read sheet never replaces it
    assert ih.refresh_current(db, [IMPORT_HEAD[:-1]] + [_imp("AE1", 9)[:-1]] * 40) is None   # columns not as expected
    r = db.execute("SELECT count(*) AS n, min(invoice_date) AS d, max(unit_price) AS p FROM import_history WHERE source = 'IMPORT IN'").fetchone()
    assert (r["n"], r["d"], float(r["p"])) == (30, date(2026, 2, 4), 31.0)


def test_api(buys, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "off")

    @contextmanager
    def conn():
        yield buys
    monkeypatch.setattr(api, "connect", conn)
    monkeypatch.setattr(auth_web, "_connect", conn)
    c = TestClient(api.app)
    d = c.get("/costing", params={"q": "shim"}).json()
    assert d["total"] == 1 and d["items"][0]["sku"] == "AE1" and len(d["sources"]) == 5
    assert "sources" not in c.get("/costing", params={"offset": 1}).json()
    assert len(c.get("/costing/item", params={"key": "AE1"}).json()["purchases"]) == 3
    assert c.get("/costing/item", params={"key": "ZZ"}).status_code == 404


def test_no_latest_rupee_rate_shows_the_one_before_and_exact_match_first(buys):
    # AE2: a newer import with a USD price but no INR yet (and an INR "0" row: not worked out), after a local buy at 650
    _hist(buys, "IMPORT IN", 3, sku="AE2", sku_written="AE2", part_number="1U3352RC", supplier="HAIQI", invoice_no="P-9",
          invoice_date=date(2026, 9, 9), received_date=date(2026, 9, 20), currency="USD", unit_price=180)
    _hist(buys, "IMPORT IN", 4, sku="AE2", sku_written="AE2", part_number="1U3352RC", supplier="HAIQI", invoice_no="P-8",
          invoice_date=date(2026, 8, 1), currency="USD", unit_price=0, inr_unit=0)
    # AE10: newer than AE1, so "AE1" would list it first without the exact-match rule
    _product(buys, "AE10", "X-10")
    buys.execute("""INSERT INTO stock_moves (source, sheet_row, sku, direction, move_date, qty, ref, party, unit_price)
                    VALUES ('manual', 99, 'AE10', 'In', '2026-12-01', 1, '', 'TAYAL BROTHERS', 10)""")
    buys.commit()
    costing._cache.update(sig=None, items=None)
    it = next(i for i in costing.search(buys, "AE2")["items"] if i["key"] == "AE2")
    assert (it["latest"]["price"], it["latest"]["inr"], it["n"]) == (180, None, 2)          # the 0 row is not a purchase
    assert (it["rate_inr"], it["rate_from_before"], it["rate_date"]) == (650, True, "2026-01-10")
    a1 = costing.search(buys, "AE1")["items"][0]
    assert (a1["key"], a1["rate_inr"], a1["rate_from_before"]) == ("AE1", 4500, False)
    assert [i["key"] for i in costing.search(buys, "ae-1")["items"]][:1] == ["AE1"]
