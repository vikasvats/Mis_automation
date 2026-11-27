"""Free local PDF invoice reader. Sample PDFs are generated with fpdf2."""

import psycopg
import pytest
from fastapi.testclient import TestClient
from fpdf import FPDF
from psycopg.rows import dict_row

from app import api
from app.extraction import ExtractionError, extract_invoice
from app.pdf_reader import (find_company, find_currency, find_date, find_invoice_number, map_header, parse_number, parse_quantity,
                            read_pdf_invoice, split_qty_rate_amount)

HEADER_LINES = [
    "TAX INVOICE",
    "Shree Ganesh Spares Pvt Ltd",
    "Plot 12, MIDC, Nagpur",
    "GSTIN: 27AABCU9603R1ZM",
    "Invoice No.: SGS/1023/26-27    Date: 12-11-2026",
    "Buyer (Bill to)",
    "M/s AEE Mining Services",
]


def make_pdf(text_lines=(), table=None, widths=None, after=()):
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=9)
    for line in text_lines:
        pdf.cell(0, 6, line, new_x="LMARGIN", new_y="NEXT")
    if table:
        pdf.ln(3)
        for row in table:
            for text, w in zip(row, widths):
                pdf.cell(w, 7, text, border=1)
            pdf.ln(7)
    pdf.ln(3)
    for line in after:
        pdf.cell(0, 6, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


TABLE = [
    ["Sl No", "Description of Goods", "Part No.", "HSN/SAC", "Quantity", "Rate", "Amount"],
    ["1", "O Ring", "140-30-16220", "40169320", "2 Nos", "250.00", "500.00"],
    ["2", "Spring", "9J5498", "73202000", "1 Nos", "1,000.00", "1,000.00"],
    ["3", "Seal kit", "XK-77-1234", "84842000", "4 Nos", "50.00", "200.00"],
    ["", "Total", "", "", "7", "", "1,700.00"],
    ["", "CGST 9%", "", "", "", "", "153.00"],
]
WIDTHS = [12, 48, 30, 22, 22, 24, 26]


@pytest.fixture
def catalog(db):
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO products (part_number, part_number_norm, sku, description, row_hash) VALUES (%s,%s,%s,%s,'x')",
            [("140-30-16220", "1403016220", "AE3115", "O Ring"), ("9J5498.CTP", "9J5498CTP", "AE10849", "Spring"),
             ("06000-06005", "0600006005", "AE1924", "Bearing")],
        )
    db.commit()
    return db


# --- small helpers -----------------------------------------------------------

@pytest.mark.parametrize("text, value", [("1,25,000.50", 125000.5), ("Rs. 250", 250.0), ("₹ 99.00", 99.0),
                                         ("1,000.00", 1000.0), ("12-11-2026", None), ("ABC", None), ("", None)])
def test_parse_number(text, value):
    assert parse_number(text) == value


def test_parse_quantity():
    assert parse_quantity("2 Nos") == (2.0, "Nos")
    assert parse_quantity("2.000 PCS") == (2.0, "PCS")
    assert parse_quantity("3") == (3.0, None)
    assert parse_quantity("abc") == (None, None)


def test_map_header_ignores_tax_columns():
    m = map_header(["Sl No", "Description of Goods", "Part No.", "HSN/SAC", "GST Rate", "Quantity", "Rate", "per", "Amount"])
    assert m == {"description": 1, "part_number": 2, "quantity": 5, "rate": 6, "unit": 7, "amount": 8}


def test_qty_rate_amount_found_by_multiplication():
    assert split_qty_rate_amount([1, 2, 250.0, 500.0]) == (2, 250.0, 500.0)   # serial no. 1 is ignored
    assert split_qty_rate_amount([3, 40169320, 50.0, 150.0]) == (3, 50.0, 150.0)


def test_find_date_does_not_confuse_financial_year():
    assert find_date(["Invoice No. Dated", "SGES/1187/26-27 14-Nov-2026"]) == "14-Nov-2026"
    assert find_date(["Bill No: 55/26-27", "Date: 03/04/2026"]) == "03/04/2026"
    assert find_date(["Dated 5 March 2026"]) == "5 March 2026"
    assert find_date(["Ref 2026-27 only"]) is None


def test_header_fields():
    assert find_invoice_number(HEADER_LINES) == "SGS/1023/26-27"
    assert find_invoice_number(["Invoice No. Dated", "AEE/77/26-27 12-Nov-26"]) == "AEE/77/26-27"  # Tally layout
    assert find_company(HEADER_LINES) == ("Shree Ganesh Spares Pvt Ltd", "AEE Mining Services")


# --- whole PDFs --------------------------------------------------------------

def test_table_invoice(catalog):
    pdf = make_pdf(HEADER_LINES, TABLE, WIDTHS, after=["Grand Total Rs. 1,853.00"])
    ext, info = read_pdf_invoice(catalog, pdf)
    assert info == {"method": "local_table", "supplier_gstin": "27AABCU9603R1ZM"}
    assert ext.company_name == "Shree Ganesh Spares Pvt Ltd"
    assert ext.buyer_name == "AEE Mining Services"
    assert ext.invoice_number == "SGS/1023/26-27"
    assert ext.invoice_date == "12-11-2026"
    assert ext.total_amount == 1853.0
    rows = [(i.part_number, i.quantity, i.unit, i.rate, i.amount) for i in ext.line_items]
    assert rows == [("140-30-16220", 2, "Nos", 250.0, 500.0), ("9J5498", 1, "Nos", 1000.0, 1000.0),
                    ("XK-77-1234", 4, "Nos", 50.0, 200.0)]  # Total and CGST rows skipped


def test_part_number_inside_description(catalog):
    table = [["S.No", "Particulars", "Qty", "Rate", "Amount"],
             ["1", "O RING 140-30-16220", "2", "250", "500"],
             ["2", "BEARING 06000-06005 SKF", "1", "900", "900"]]
    ext, _ = read_pdf_invoice(catalog, make_pdf(HEADER_LINES, table, [14, 80, 20, 30, 30]))
    assert [(i.part_number, i.description, i.quantity) for i in ext.line_items] == [
        ("140-30-16220", "O RING 140-30-16220", 2), ("06000-06005", "BEARING 06000-06005 SKF", 1)]


def test_no_table_falls_back_to_known_part_numbers(catalog):
    lines = HEADER_LINES + ["140-30-16220 O Ring 2 Nos 250.00 500.00", "Thank you for your business",
                            "06000-06005 Bearing 3 Nos 300.00 900.00"]
    ext, info = read_pdf_invoice(catalog, make_pdf(lines))
    assert info["method"] == "local_lines"
    assert [(i.part_number, i.quantity, i.rate, i.amount) for i in ext.line_items] == [
        ("140-30-16220", 2, 250.0, 500.0), ("06000-06005", 3, 300.0, 900.0)]
    assert any("No item table" in w for w in ext.warnings)


def test_find_currency():
    assert find_currency("cap.soc. € 3.209.709,00\nCurrency USD") == "USD"   # written code beats € in letterhead
    assert find_currency("Grand Total Rs. 1,853.00") == "INR"
    assert find_currency("Total € 120,00") == "EUR"
    assert find_currency("Total 120.00") is None


def test_borderless_item_rows_beat_a_tax_summary_table(catalog):
    """Export invoice (e.g. USCO, Italy): item rows have no table borders, and the only real table is a
    tax summary. The rows must be read, not the summary."""
    lines = ["USCO S.p.A.", "cap.soc. 3.209.709,00", "Invoice", "invoice no. Document date Page Customer",
             "VEXT-2601997 05/11/2026 1 / 2 C20575", "Currency USD",
             "Item number Typed Item Description Made in H.S. Code Qty Unit price Amount VAT",
             "1 140-30-16220 O RING CHN 3926909790 PCS 148 0.12 17.76 ART.8/1A",
             "01 ITR",
             "Customer reference: Packing Slip: Quantity : 148.00 Ship date : 11/5/2026",
             "2 6150.41.2302 LEVER ASS.Y CHN 8409990090 PCS 44 31.10 1,368.40 ART.8/1A",
             "3 06000-06005 SEAL KIT HYDR CYL ITA 8484900090 PCS 31 13.05 404.55 ART.8/1A"]
    tax = [["Sales tax code", "Description", "Taxable Amount", "Sales tax amount"],
           ["ART.8/1A", "Art. 8/1A", "1,790.71", "0.00"]]
    ext, info = read_pdf_invoice(catalog, make_pdf(lines, tax, [40, 40, 40, 40], after=["INVOICE TOTAL USD 1,790.71"]))
    assert info["method"] == "local_rows"
    assert ext.currency == "USD"
    assert [(i.part_number, i.description, i.quantity, i.unit, i.rate, i.amount) for i in ext.line_items] == [
        ("140-30-16220", "O RING", 148, "PCS", 0.12, 17.76),
        ("6150.41.2302", "LEVER ASS.Y", 44, "PCS", 31.10, 1368.40),
        ("06000-06005", "SEAL KIT HYDR CYL", 31, "PCS", 13.05, 404.55)]


# --- purchase order layout (client code above description, part no. inside it) ---

PO_HEADER = [
    "MEGHA TEST INFRA PROJECTS LTD",
    "An ISO 9001-2015 Company",
    "PURCHASE ORDER",
    "Vendor Code : 21001789 Purchase Order No. : 5800099999",
    "Vendor Name : MY OWN CO ENTERPRISES Purchase Ord. Dt. : 22.10.2026",
    "Vendor GSTIN : 07AALPG2743F1ZW Purchaser GSTIN : 29AAECM7627A1ZJ",
    "MY OWN CO ENTERPRISES Bill To :",
]
PO_ROWS = [
    ("S.No", "Material Code & Description", "HSN", "Quantity", "UoM", "Unit Rate", "Disc", "IGST%", "INR Amount"),
    ("1", "1300044516\nTRACK LINK LH - 14733931", "84799030", "3.000", "NOS", "1350.00", "5%", "18.0", "4,050.00"),
    ("2", "1300043263\nSEAL - VOE14723460", "84842000", "8.000", "NOS", "25.00", "5%", "18.0", "200.00"),
    ("3", "1300009204\nSCREW;OEM:14880552,VOLVO", "84799030", "50.000", "NOS", "45.00", "5%", "18.0", "2,250.00"),
    ("4", "1300074205\nBOTTOM ROLLER-14743649", "84314930", "4.000", "NOS", "12800.00", "5%", "18.0", "51,200.00"),
    ("5", "1300116169\nV BELT PULLEY - VOE24585907", "84835090", "1.000", "NOS", "11800.00", "5%", "18.0", "11,800.00"),
    ("6", "1300012057\nV-BELTTENSIONER;REF:22089218", "84835090", "1.000", "NOS", "5500.00", "5%", "18.0", "5,500.00"),
]
SCHEDULE = [("Item no.", "Material Code", "Material Description", "Quantity", "Delivery Date"),
            ("1", "1300044516", "TRACK LINK LH - 14733931", "3.000", "05.11.2026"),
            ("2", "1300043263", "SEAL - VOE14723460", "8.000", "05.11.2026")]


def make_po_pdf():
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=8)
    for line in PO_HEADER:
        pdf.cell(0, 5, line, new_x="LMARGIN", new_y="NEXT")
    with pdf.table(col_widths=(10, 62, 18, 18, 12, 20, 12, 14, 24), text_align="LEFT") as table:
        for r in PO_ROWS:
            row = table.row()
            for c in r:
                row.cell(c)
    pdf.cell(0, 6, "Total Amount 75,000.00", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 6, "Invoice Value 88,500.00", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    with pdf.table(col_widths=(16, 30, 70, 22, 30), text_align="LEFT") as table:
        for r in SCHEDULE:
            row = table.row()
            for c in r:
                row.cell(c)
    return bytes(pdf.output())


@pytest.fixture
def po_catalog(db):
    with db.cursor() as cur:
        cur.execute("INSERT INTO products (part_number, part_number_norm, sku, description, row_hash) "
                    "VALUES ('24585907', '24585907', 'AE12226', 'V Belt Pulley', 'x'), "
                    "('14729840', '14729840', 'AE11760', 'Seal', 'x')")
    db.commit()
    return db


def test_purchase_order(po_catalog, monkeypatch):
    monkeypatch.setenv("OWN_COMPANY_NAME", "MY OWN CO ENTERPRISES")
    monkeypatch.setenv("OWN_GSTIN", "07AALPG2743F1ZW")
    monkeypatch.delenv("INVOICE_READER", raising=False)
    out = extract_invoice(po_catalog, make_po_pdf(), "po.pdf", "application/pdf")
    d = out["document"]
    assert d["document_type"] == "purchase_order"
    assert d["company_name"] == "MEGHA TEST INFRA PROJECTS LTD"   # the client, not us
    assert d["invoice_number"] == "5800099999"
    assert d["invoice_date"] == "22.10.2026"
    assert d["supplier_gstin"] == "29AAECM7627A1ZJ"                # our own GSTIN skipped
    assert d["total_amount"] == 88500.0
    got = [(x["invoice"]["client_code"], x["invoice"]["part_number"], x["invoice"]["quantity"], x["invoice"]["rate"])
           for x in out["lines"]]
    assert got == [("1300044516", "14733931", 3, 1350), ("1300043263", "VOE14723460", 8, 25),
                   ("1300009204", "14880552", 50, 45), ("1300074205", "14743649", 4, 12800),
                   ("1300116169", "VOE24585907", 1, 11800), ("1300012057", "22089218", 1, 5500)]  # schedule not doubled
    status = {x["invoice"]["part_number"]: x["status"] for x in out["lines"]}
    assert status["VOE24585907"] == "found"          # same as 24585907 in the list (VOE prefix optional)
    assert out["lines"][4]["results"][0]["sku"] == "AE12226"
    assert status["VOE14723460"] == "not_found"      # 14729840 is a different part, not a typo
    assert status["14733931"] == "not_found"


@pytest.mark.parametrize("text, part", [
    ("TRACK LINK LH - 14733931", "14733931"),
    ("SEAL - VOE14723460", "VOE14723460"),
    ("SCREW;OEM:14880552,VOLVO", "14880552"),
    ("NUT;REF:14663702", "14663702"),
    ("BOTTOM ROLLER-14743649", "14743649"),
    ("HEXAGON SCREW;OEM:VOE997990,VOLV O", "VOE997990"),
    ("V- BELTTENSIONER;REF:22089218", "22089218"),
    ("O RING", None),
    ("SEAL KIT 2 NOS DATED 12.11.2026", None),
])
def test_pick_part_number_from_description(text, part):
    from app.pdf_reader import Catalog, pick_part_number
    assert pick_part_number(text, Catalog())[0] == part


def test_client_code_is_not_taken_as_part_number():
    from app.pdf_reader import Catalog, pick_part_number
    assert pick_part_number("1300044516 TRACK LINK - 14733931", Catalog(), {"1300044516"})[0] == "14733931"


def test_scanned_pdf_without_text_is_rejected_clearly(catalog):
    pdf = FPDF()
    pdf.add_page()
    pdf.rect(10, 10, 100, 50)
    with pytest.raises(ExtractionError, match="scan") as e:
        read_pdf_invoice(catalog, bytes(pdf.output()))
    assert e.value.status_code == 422


def test_damaged_pdf(catalog):
    with pytest.raises(ExtractionError, match="could not be opened"):
        read_pdf_invoice(catalog, b"%PDF-1.4 garbage")


def test_full_flow_matches_products(catalog, monkeypatch):
    monkeypatch.delenv("INVOICE_READER", raising=False)
    out = extract_invoice(catalog, make_pdf(HEADER_LINES, TABLE, WIDTHS), "inv.pdf", "application/pdf")
    assert out["method"] == "local_table"
    assert out["document"]["supplier_gstin"] == "27AABCU9603R1ZM"
    # 9J5498 on the bill = 9J5498.CTP in the list (same part, make suffix): found, not "did you mean"
    assert [x["status"] for x in out["lines"]] == ["found", "found", "not_found"]
    assert out["lines"][0]["results"][0]["sku"] == "AE3115"
    assert [x["part_number"] for x in out["lines"][1]["results"]] == ["9J5498.CTP"]


def test_images_need_pdf_in_local_mode(catalog, monkeypatch):
    monkeypatch.delenv("INVOICE_READER", raising=False)
    with pytest.raises(ExtractionError, match="as a PDF") as e:
        extract_invoice(catalog, b"\x89PNG\r\n\x1a\n...", "photo.png", "image/png")
    assert e.value.status_code == 415


def test_upload_endpoint_local(catalog, test_db_url, monkeypatch):
    monkeypatch.delenv("INVOICE_READER", raising=False)
    monkeypatch.setattr(api, "connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    r = TestClient(api.app).post("/invoices/extract",
                                 files={"file": ("inv.pdf", make_pdf(HEADER_LINES, TABLE, WIDTHS), "application/pdf")})
    assert r.status_code == 200, r.text
    assert r.json()["document"]["invoice_number"] == "SGS/1023/26-27"
