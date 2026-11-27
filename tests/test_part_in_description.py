"""APCO-style POs: the "Item Code" column holds the buyer's own code, the real part number is in the description."""
from psycopg.types.json import Jsonb

from app.extraction import InvoiceExtraction, LineItem, match_extraction
from app.pdf_reader import Catalog, _row_to_item, map_header


def add(db, part, sku, desc, extra):
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
               "VALUES (%s, %s, %s, %s, %s, 'x')", (part, part.upper().replace("/", "").replace(".", ""), sku, desc, Jsonb(extra)))


def seed(db):
    add(db, "400/02176", "AE6058", "Tooth Kit", {"REPL. NO.": "1U3352 / 9W8552"})
    add(db, "CAT-320", "AE12217", "Side Cutter", {"REPL. NO.": "3572713+3572714"})
    db.commit()


def test_pdf_table_item_code_column_is_the_buyers_code(db):
    seed(db)
    cat = Catalog.load(db)
    header = ["Sr. No.", "Item Code", "HSN", "Description", "Unit", "Qty", "Rate (INR)", "Amount"]
    m = map_header(header)
    row = ["2", "3183000122", "84314990", "TIP LONG - 1U3352\nFORGING RC", "NOS", "36.000", "1,190.00", "42,840.00"]
    it = _row_to_item(row, m, cat)
    assert (it.part_number, it.client_code) == ("1U3352", "3183000122")      # the REPL number is a known number
    # nothing known in the description: the column's code stays (never a guess)
    row2 = ["4", "3183001713", "84314990", "SIDE CUTTER RH 3572696 INDIAN", "NOS", "12.000", "3,000.00", "36,000.00"]
    it2 = _row_to_item(row2, m, cat)
    assert it2.part_number == "3183001713" and it2.client_code is None


def test_any_reader_falls_back_to_a_known_number_in_the_description(db):
    """Gemini / email text: part_number = the buyer's code, found nothing -> the description's known number."""
    seed(db)
    doc = InvoiceExtraction(document_type="purchase_order", company_name="APCO", buyer_name=None, invoice_number="2100141004",
                            invoice_date=None, currency="INR", total_amount=None, warnings=[],
                            line_items=[LineItem(part_number="3183000122", description="TIP LONG - 1U3352 FORGING RC",
                                                 quantity=36, unit="NOS", rate=1190, amount=42840),
                                        LineItem(part_number="3183001713", description="SIDE CUTTER RH 3572696 INDIAN",
                                                 quantity=12, unit="NOS", rate=3000, amount=36000)])
    out = match_extraction(db, doc)
    l1, l2 = out["lines"]
    assert l1["status"] == "found" and l1["results"][0]["sku"] == "AE6058"
    assert (l1["invoice"]["part_number"], l1["invoice"]["client_code"]) == ("1U3352", "3183000122")
    assert l2["status"] == "not_found" and l2["invoice"]["part_number"] == "3183001713"    # unknown stays unknown


def test_rate_not_read_is_amount_divided_by_qty(db):
    """The PO's line amount and qty were read but not the rate (24,000 for 2 pcs): rate 12,000 with a note to
    check, never an empty rate next to an amount. Only qty + rate: the amount is qty x rate."""
    seed(db)
    doc = InvoiceExtraction(document_type="purchase_order", company_name="X", buyer_name=None, invoice_number="4200478382",
                            invoice_date=None, currency="INR", total_amount=44349.12, warnings=[],
                            line_items=[LineItem(part_number="8D8787", description="SPROCKET", quantity=2, unit="Nos", rate=None, amount=24000),
                                        LineItem(part_number="5T0731", description="LINK", quantity=2, unit="Nos", rate=792, amount=None),
                                        LineItem(part_number="2G6377", description="SPROCKET", quantity=1, unit="Nos", rate=None, amount=None)])
    a, b, c = match_extraction(db, doc)["lines"]
    assert a["invoice"]["rate"] == 12000 and "12,000.00 = Amount 24,000.00" in a["check"]
    assert b["invoice"]["amount"] == 1584 and b["check"] is None
    assert c["invoice"]["rate"] is None and c["check"] is None      # nothing to work it out from: stays empty
