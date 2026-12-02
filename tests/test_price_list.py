"""Price lists per client (quotations step 4): read an Excel / CSV, match (preview, nothing saved), save with a
click, the change log, the rate suggested in a quotation, saving an approved quotation's rates."""
import io
import uuid
from datetime import date, timedelta

import openpyxl
import pytest

from app import price_list as pl
from app import quotation as qt
from tests.test_orders import products  # noqa: F401  (AE11248 Case1650.Segment, AE11538 M18X65 MM "Hex Bolt")

ADMIN = {"username": "boss", "role": "admin"}
STAFF = {"username": "ramesh", "role": "staff"}
PARTY = "KNOWTEQ EQUIPCARE LLP"


def xlsx(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def test_reading_files():
    data = xlsx([["KNOWTEQ RATE CONTRACT 2026"], [], ["S.No", "Customer Part No", "Material Description", "UOM", "Unit Rate (Rs)", "Total Amount"],
                 [1, "Case1650.Segment", "Segment", "SET", 8700, 17400], [2, "", "Hex Bolt", "NOS", "₹1,250.50", ""], [3, "", "", "", "", ""]])
    rows = pl.read_file(data, "rates.xlsx")
    assert [(r["row"], r["client_part"], r["description"], r["rate"]) for r in rows] == [
        (4, "Case1650.Segment", "Segment", 8700), (5, "", "Hex Bolt", pl._num("1250.50"))]
    csv = "SKU,Part No,Price\nAE11538,M18X65 MM,Rs 90/-\nAE11248,,abc\n".encode()
    rows = pl.read_file(csv, "x.csv")
    assert [(r["sku"], r["part"], r["rate"], r["rate_text"]) for r in rows] == [("AE11538", "M18X65 MM", 90, "Rs 90/-"), ("AE11248", "", None, "abc")]
    with pytest.raises(pl.PriceListError, match="No heading row"):
        pl.read_file(b"just,some\nwords,here\n", "x.csv")


def test_preview_matches_without_saving(db, products):  # noqa: F811
    rows = pl.read_file(xlsx([["SKU", "Client Part No", "Description", "Rate"], ["AE11538", "KN-1", "", 85], ["", "Case1650.Segment", "", 9000],
                              ["", "", "Hex Bolt", 80], ["", "ZZZ-404", "", 10], ["", "Case1650.Segment", "", "call"]]), "a.xlsx")
    p = pl.preview(db, PARTY, rows)
    got = [(r["status"], r["pick"], r["rate"], r.get("problem")) for r in p["rows"]]
    assert got[0] == ("found", "AE11538", 85, None) and got[1] == ("found", "AE11248", 9000, None)
    assert got[2][0] == "choose" and got[2][1] is None and "AE11538" in [o["sku"] for o in p["rows"][2]["options"]]  # words: offered only
    assert got[3][0] == "not_found" and got[4][3] == 'rate "call" is not a number'
    assert db.execute("SELECT count(*) AS n FROM price_list").fetchone()["n"] == 0
    with pytest.raises(pl.PriceListError, match="Choose the client"):
        pl.preview(db, " ", rows)


def test_save_list_log_and_remove(db, products):  # noqa: F811
    r = pl.save(db, PARTY, [{"sku": "ae11248", "rate": "9000", "client_part": "KN-1"}, {"sku": "AE11538", "rate": 85}], ADMIN, "Excel: a.xlsx")
    assert r == {"status": "ok", "saved": 2, "changed": 2, "same": 0, "party": PARTY}
    r = pl.save(db, "knowteq equipcare", [{"sku": "AE11248", "rate": 9500}, {"sku": "AE11538", "rate": 85}], ADMIN, "typed",
                (date.today() + timedelta(days=30)).isoformat())
    assert (r["changed"], r["same"]) == (1, 1)
    li = pl.listing(db, PARTY)
    seg = next(x for x in li["rows"] if x["sku"] == "AE11248")
    assert seg["rate"] == 9500 and seg["client_part"] == "KN-1" and seg["part_number"] == "Case1650.Segment" and seg["source"] == "typed"
    assert [(x["sku"], x["old_rate"], x["new_rate"]) for x in li["log"]][:1] == [("AE11248", 9000, 9500)]
    assert li["clients"][0]["items"] == 2
    with pytest.raises(pl.PriceListError, match="AE99999 is not in the item list"):
        pl.save(db, PARTY, [{"sku": "AE99999", "rate": 5}, {"sku": "AE11248", "rate": 1}], ADMIN, "typed")
    assert pl.listing(db, PARTY)["rows"][0]["rate"] == 9500             # nothing saved when one row is wrong
    with pytest.raises(pl.PriceListError, match="rate is not right"):
        pl.save(db, PARTY, [{"sku": "AE11248", "rate": "0"}], ADMIN, "typed")
    pl.remove(db, PARTY, "AE11538", ADMIN)
    assert [x["sku"] for x in pl.listing(db, PARTY)["rows"]] == ["AE11248"] and pl.listing(db, PARTY)["log"][0]["new_rate"] is None


def test_quotation_suggests_the_price_list_rate(db, products):  # noqa: F811
    pl.save(db, PARTY, [{"sku": "AE11248", "rate": 9000}], ADMIN, "typed")
    pl.save(db, PARTY, [{"sku": "AE11538", "rate": 70}], ADMIN, "typed", (date.today() - timedelta(days=1)).isoformat())   # expired
    s = qt.suggest(db, PARTY, ["AE11248", "AE11538"])["items"]
    assert s["AE11248"]["price_list"]["rate"] == 9000 and s["AE11538"]["price_list"] is None
    assert qt.suggest(db, "SOMEONE ELSE", ["AE11248"])["items"]["AE11248"]["price_list"] is None


def test_approval_can_save_the_rates(db, products):  # noqa: F811
    b = {"request_id": str(uuid.uuid4()), "party": PARTY, "quote_date": date.today().isoformat(),
         "lines": [{"sku": "AE11248", "qty": 1, "rate": 9100, "client_part": "KN-1"}, {"sku": "AE11538", "qty": 5, "rate": 88}]}
    q = qt.save(db, b, STAFF)["quotation"]
    qt.submit(db, q["id"], STAFF)
    a = qt.approve(db, q["id"], ADMIN, "", to_price_list=True)
    assert a["price_list"]["saved"] == 2 and a["quotation"]["events"][-1]["action"] == "rates saved to price list"
    rows = {x["sku"]: x for x in pl.listing(db, PARTY)["rows"]}
    assert rows["AE11248"]["rate"] == 9100 and rows["AE11248"]["client_part"] == "KN-1" and rows["AE11538"]["source"] == f"approved {q['quote_no']}"
    q2 = qt.save(db, dict(b, request_id=str(uuid.uuid4())), STAFF)["quotation"]
    qt.submit(db, q2["id"], STAFF)
    assert "price_list" not in qt.approve(db, q2["id"], ADMIN)          # not ticked: the price list is not touched


def test_approval_keeps_an_imported_contract_rate(db, products):  # noqa: F811
    pl.save(db, PARTY, [{"sku": "AE11538", "rate": 80}], ADMIN, "Excel: contract.xlsx", (date.today() + timedelta(days=90)).isoformat())
    b = {"request_id": str(uuid.uuid4()), "party": PARTY, "quote_date": date.today().isoformat(),
         "lines": [{"sku": "AE11248", "qty": 1, "rate": 9100}, {"sku": "AE11538", "qty": 5, "rate": 95}]}
    q = qt.save(db, b, STAFF)["quotation"]
    qt.submit(db, q["id"], STAFF)
    r = qt.approve(db, q["id"], ADMIN, "", to_price_list=True)["price_list"]
    assert r["saved"] == 1 and r["kept"] == ["AE11538"]
    rows = {x["sku"]: x for x in pl.listing(db, PARTY)["rows"]}
    assert rows["AE11538"]["rate"] == 80 and rows["AE11538"]["valid_until"] and rows["AE11248"]["rate"] == 9100


def test_headings_and_big_files(db, products):  # noqa: F811
    assert [pl._col_kind(pl._h(h)) for h in ["Part Description", "Item Name", "Customer Part No", "Part No.", "Disc %",
                                              "Rate after Disc", "Total Price", "GST Amount", "SKU Code", "Unit Price (Rs)"]] == \
        ["description", "description", "client_part", "part", None, "rate", None, None, "sku", "rate"]
    rows = pl.read_file(xlsx([["Part No", "Old Rate", "New Rate"], ["Case1650.Segment", 100, 120]]), "a.xlsx")
    assert rows[0]["rate"] == 120 and rows[0]["rate_col"] == "New Rate"
    big = [["SKU", "Rate"]] + [["AE11248", 9000]] * 450 + [["Case1650.Segment", 8000]] * 300   # 750 rows: searched in parts
    p = pl.preview(db, PARTY, pl.read_file(xlsx(big), "big.xlsx"))
    assert len(p["rows"]) == 750 and p["summary"]["found"] == 750 and p["rows"][-1]["pick"] == "AE11248"
