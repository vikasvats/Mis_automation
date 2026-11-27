"""Part number + make on the document -> the SKU of that make; samples are never marked as the pick."""
import pytest
from psycopg.types.json import Jsonb

from app.extraction import InvoiceExtraction, LineItem, make_tokens, match_extraction, product_makes


@pytest.fixture
def cat(db):
    rows = [("7Y1434.IMP", "7Y1434IMP", "AE9793", "Spacer", {"MAKE": "IMP"}),
            ("7Y1434.ITR", "7Y1434ITR", "AE9794", "Spacer", {"MAKE": "ITR"}),
            ("7Y1434.Sample", "7Y1434SAMPLE", "AE9799", "Spacer", {"MAKE": "ITR (Sample)"}),
            ("14547983", "14547983", "AE1437", "Cover", {"MAKE": "SAMPLE"}),
            ("14547983.CTP", "14547983CTP", "AE1438", "Cover", {"MAKE": "CTP"}),
            ("M20X50 MM.CTP", "M20X50MMCTP", "AE11559", "Hex Bolt", {"MAKE": "CTP"}),
            ("M20X50 MM.MPS/UNB", "M20X50MMMPSUNB", "AE11560", "Hex Bolt", {"MAKE": "Unbraco"})]
    with db.cursor() as cur:
        cur.executemany("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                        "VALUES (%s, %s, %s, %s, %s, 'x')", [(a, b, c, d, Jsonb(e)) for a, b, c, d, e in rows])
    db.commit()
    return db


def line(cat, part, make=None, desc=None):
    doc = InvoiceExtraction(document_type="purchase_order", company_name=None, buyer_name=None, invoice_number=None,
                            invoice_date=None, currency=None, total_amount=None, warnings=[],
                            line_items=[LineItem(part_number=part, make=make, description=desc, quantity=1, unit=None,
                                                 rate=None, amount=None)])
    return match_extraction(cat, doc)["lines"][0]


def test_tokens():
    assert make_tokens("CTP / ITR") == {"CTP", "ITR"} and make_tokens("Indian") == {"IND"}
    assert product_makes({"part_number": "M20X50 MM.MPS/UNB", "extra": {"MAKE": "Unbraco"}}) == {"MPS", "UNB"}


def test_make_column_picks_that_sku_others_stay(cat):
    l = line(cat, "7Y1434", make="ITR")
    first = l["results"][0]
    assert (first["sku"], first["make_match"]) == ("AE9794", "ITR")
    assert {r["sku"] for r in l["results"]} >= {"AE9793"}                  # the IMP one is still an option
    assert not any(r.get("make_match") for r in l["results"][1:])


def test_make_needs_the_full_part_number(cat):
    """7Y143 is only part of 7Y1434: the make ITR must not pick 7Y1434.ITR."""
    assert not any(r.get("make_match") for r in line(cat, "7Y143", make="ITR")["results"])


def test_make_word_in_description(cat):
    l = line(cat, "M20X50MM", desc="BOLT M20X50MM UNBRACO 10.9")
    assert l["results"][0]["sku"] == "AE11560" and l["results"][0]["make_match"] == "UNB"


def test_no_make_nothing_marked_and_sample_flagged(cat):
    l = line(cat, "7Y1434")
    assert not any(r.get("make_match") for r in l["results"])
    assert {r["sku"]: r["is_sample"] for r in l["results"]}.get("AE9799") is True


def test_sample_never_marked_by_make(cat):
    l = line(cat, "7Y1434", make="ITR")        # the ITR sample also has make ITR: still only AE9794
    assert [r["sku"] for r in l["results"] if r.get("make_match")] == ["AE9794"]
    l = line(cat, "14547983", make="SAMPLE")
    assert not any(r.get("make_match") for r in l["results"])


def test_two_skus_same_make_nobody_marked(cat):
    cat.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                "VALUES ('7Y1434.ITR.HYD', '7Y1434ITRHYD', 'AE9794.HYD', 'Spacer', %s, 'x')", (Jsonb({"MAKE": "ITR"}),))
    cat.commit()
    assert not any(r.get("make_match") for r in line(cat, "7Y1434", make="ITR")["results"])
