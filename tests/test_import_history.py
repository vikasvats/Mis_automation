"""Import purchase history: every cell kept, values cleaned, products linked only when certain."""
from datetime import date
from decimal import Decimal

import pytest
from psycopg.types.json import Jsonb

from app import import_history as h

REGISTER = h.SOURCES["register"]
CSV = (
    "SKU CODE,Month,Invoice Date,Invoice NO,Supplier name,Description,Part No ,Make,QTY,(Euro/USD/SGD), UNIT PRICE ,Weight        , FACTOR , INR\n"
    ",Apr-25,10/02/2025,GZ-AE25001,LUOYANG GUANZHUO,TEETH,1U3352RC,,450,USD,7.49,7,101.62,761.1338\n"   # 2 products
    "AE9960,May-25,04-03-2025,DC-1,DAECHANG FORGING,ROLLER,8E5600,,2,USD,$0.27,366 kGS,92.79,$31.05\n"  # SKU written
    ",May-25,04-03-25,DC-1,DAECHANG FORGING,ROLLER,8E5600,,2,usd,970,,92.79,\n"                       # 8E5600 = 8E5600.KTSU
    ',Jun-25,15-07-2025,X-9,MTW,EDGE,"D65-510MM , 20 MM",,1,USD,abc,,1,\n'                         # date after month, bad price
    "AE12065.WH,Jun-25,01-06-2025,X-9,MTW,PIN,3290411,,1,EUR,5,,1,5\n"                              # SKU no longer in list
    ",Jun-25,01-06-2025,X-9,MTW,SAMPLE,7Y1434,,1,USD,5,,1,5\n"                                      # only a sample
    ",,,,,,,,,,,,,\n"                                                                              # empty row skipped
)


@pytest.fixture
def index(db):
    rows = [("8E5600.KTSU", "8E5600KTSU", "AE9960", "Upper Roller", {"MAKE": "KTSU"}),
            ("1U3352RC", "1U3352RC", "AE4347", "Tooth", {}), ("1U3352RC", "1U3352RC", "AE4347.DEL", "Tooth", {}),
            ("7Y1434.Sample", "7Y1434SAMPLE", "AE9799", "Spacer", {"MAKE": "ITR (Sample)"})]
    with db.cursor() as cur:
        cur.executemany("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                        "VALUES (%s, %s, %s, %s, %s, 'x')", [(a, b, c, d, Jsonb(e)) for a, b, c, d, e in rows])
    db.commit()
    return h.ProductIndex(db)


def test_parse_keeps_raw_cleans_values_and_links_carefully(index):
    p = h.parse(REGISTER, CSV, index)
    assert p.missing_headers == [] and len(p.rows) == 6
    r1, r2, r3, r4, r5, r6 = p.rows
    assert r1["raw"]["Part No"] == "1U3352RC" and r1["source_row"] == 2
    assert (r1["link"], r1["link_note"]) == (None, "2 products have this part number: choose one")
    assert (r1["invoice_date"], r1["quantity"], r1["unit_price"], r1["weight_kg"]) == (date(2025, 2, 10), 450, Decimal("7.49"), 7)
    assert (r2["sku"], r2["link"]) == ("AE9960", "sku")
    assert (r2["unit_price"], r2["weight_kg"], r2["inr_unit"]) == (Decimal("0.27"), 366, Decimal("31.05"))
    assert r2["raw"]["UNIT PRICE"] == "$0.27" and r2["problems"] == []            # the cell as written is kept
    assert (r3["sku"], r3["link"], r3["invoice_date"], r3["currency"]) == ("AE9960", "part number", date(2025, 3, 4), "USD")
    assert "(= 8E5600.KTSU)" in r3["link_note"]
    assert r4["unit_price"] is None and any('Unit Price "abc"' in x for x in r4["problems"])
    assert any("after its month" in x for x in r4["problems"])                     # 15-07 under Jun-25
    assert (r5["link"], r5["link_note"]) == (None, "SKU AE12065.WH is not in the item list")
    assert (r6["link"], r6["link_note"]) == (None, "only a SAMPLE has this part number")


def test_save_replaces_the_source_and_never_duplicates(db, index):
    p = h.parse(REGISTER, CSV, index)
    assert h.save(db, REGISTER, p) == 6
    assert h.save(db, REGISTER, p) == 6                                            # again: replaced, not doubled
    rows = db.execute("SELECT source_row, sku, link, raw FROM import_history ORDER BY source_row").fetchall()
    assert [r["source_row"] for r in rows] == [2, 3, 4, 5, 6, 7]
    assert rows[1]["raw"]["Weight"] == "366 kGS" and rows[1]["sku"] == "AE9960"


def test_report_counts(index):
    text = h.report(REGISTER, h.parse(REGISTER, CSV, index))
    assert "6 rows" in text and "sku 1" in text and "part number 1" in text and "not linked 4" in text


def test_numbers_and_dates():
    probs = []
    assert h.clean_number("1,250.50", "x", probs) == Decimal("1250.50")
    assert h.clean_number("0.56 (KG)", "x", probs) == Decimal("0.56")
    assert h.clean_number("", "x", probs) is None and probs == []
    assert h.clean_date("10/02/25", "d", probs) == date(2025, 2, 10)
    assert h.clean_date("2026-11-21T00:00:00", "d", probs) == date(2026, 11, 21)
    assert h.clean_date("31/02/2025", "d", probs) is None and "not a date" in probs[-1]
    assert h.month_end("Oct-2025") == date(2025, 10, 31) and h.month_end("Feb-24") == date(2024, 2, 29)
