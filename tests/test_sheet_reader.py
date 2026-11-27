"""AEE Agent reads Excel / CSV uploads (free, offline); Gemini only gets the cells as text."""
import datetime as dt
import io

import openpyxl
import pytest

from app import extraction
from app.extraction import CSV_TYPE, XLS_TYPE, XLSX_TYPE, ExtractionError, InvoiceExtraction, LineItem, detect_media_type


def xlsx(rows, extra_sheet=None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "PO"
    for r in rows:
        ws.append(r)
    if extra_sheet:
        hidden = wb.create_sheet("Old")
        hidden.append(["Part No.", "Description", "Qty"])
        hidden.append(["SHOULD-NOT-READ", "Hidden sheet", 9])
        hidden.sheet_state = "hidden"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


PO_ROWS = [
    ["MEGHA ENGINEERING & INFRASTRUCTURES LTD"],
    ["PURCHASE ORDER"],
    ["Purchase Order No. :", 5800013135, None, "Purchase Ord. Dt. :", dt.datetime(2026, 11, 19)],
    [],
    ["S.No", "Part No.", "Description", "Qty", "UoM", "Unit Rate", "Amount"],
    [1, "335/C2564", "ROLLER LOWER ASSY", 2, "NOS", 5300, "=D6*F6"],   # formula never calculated by Excel: amount stays empty, qty × rate still read
    [2, "JHP0044", "WASHER", 4, "NOS", 20.0, 80],
    [None, None, "Total Amount", None, None, None, 10680],
]


@pytest.fixture
def products(db):
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) VALUES "
               "('JS-145.Upper Roller.Imp', 'JS145UPPERROLLERIMP', 'AE9803', 'Upper Roller', '{\"REPL. NO.\": \"335/C2564\"}', 'x'), "
               "('M20.Washer.UNB', 'M20WASHERUNB', 'AE10515', 'Plain Washer', '{\"REPL. NO.\": \"JHP0044\"}', 'x')")
    db.commit()
    return db


def test_media_type_detection():
    data = xlsx(PO_ROWS)
    assert detect_media_type("po.xlsx", None, data) == XLSX_TYPE
    assert detect_media_type("blob", "application/octet-stream", data) == XLSX_TYPE   # zip magic, no extension
    assert detect_media_type("po.xls", None, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 20) == XLS_TYPE
    assert detect_media_type("enq.csv", None, b"Part No,Qty\nAB1,2\n") == CSV_TYPE
    with pytest.raises(ExtractionError, match="spreadsheet"):
        detect_media_type("notes.docx", None, b"PK\x03\x04....")


def test_excel_po_read_free_and_matched(products, monkeypatch):
    monkeypatch.setenv("INVOICE_READER", "auto")
    monkeypatch.setattr(extraction, "read_with_ai", lambda *a, **k: pytest.fail("AI must not be called"))
    out = extraction.extract_invoice(products, xlsx(PO_ROWS, extra_sheet=True), "po.xlsx", None)
    assert out["method"] == "local_sheet"
    d = out["document"]
    assert (d["document_type"], d["invoice_number"], d["invoice_date"]) == ("purchase_order", "5800013135", "19.11.2026")
    lines = out["lines"]
    assert [(l["invoice"]["part_number"], l["invoice"]["quantity"], l["invoice"]["rate"]) for l in lines] == [
        ("335/C2564", 2, 5300), ("JHP0044", 4, 20)]                    # total row and hidden sheet skipped
    assert [(l["status"], l["results"][0]["sku"]) for l in lines] == [("found", "AE9803"), ("found", "AE10515")]


def test_csv_enquiry_semicolons(products):
    data = "Item code;Description;Quantity\n335/C2564;Roller;2\nJHP0044;Washer;4\n".encode("cp1252")
    out = extraction.extract_invoice(products, data, "enquiry.csv", "text/csv", reader="free")
    assert [l["results"][0]["sku"] for l in out["lines"]] == ["AE9803", "AE10515"]


def fake_ai(calls):
    def read(provider, data, media_type, text=None, kind="email"):
        calls.append((provider, data, kind, text))
        return InvoiceExtraction(document_type="quotation", company_name="X", buyer_name=None, invoice_number="Q1",
                                 invoice_date=None, currency=None, total_amount=None, warnings=[],
                                 line_items=[LineItem(part_number="JHP0044", description=None, quantity=1, unit=None,
                                                      rate=None, amount=None)])
    return read


def test_no_table_goes_to_gemini_as_text_only_in_auto(products, monkeypatch):
    calls = []
    monkeypatch.setattr(extraction, "read_with_ai", fake_ai(calls))
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    data = xlsx([["Dear sir, please quote:"], ["need washer JHP0044 one piece urgently"]])
    out = extraction.extract_invoice(products, data, "mail.xlsx", None, reader="both")
    provider, sent_bytes, kind, text = calls[0]
    assert (provider, sent_bytes, kind) == ("gemini", None, "sheet")   # the file itself is never sent
    assert "JHP0044" in text and out["method"] == "gemini"
    # AEE Agent only: nothing goes to Gemini, the page shows "no item table"
    calls.clear()
    out = extraction.extract_invoice(products, data, "mail.xlsx", None, reader="free")
    assert calls == [] and out["lines"] == [] and "No item table" in out["document"]["warnings"][0]


def test_gemini_chosen_reads_every_sheet(products, monkeypatch):
    calls = []
    monkeypatch.setattr(extraction, "read_with_ai", fake_ai(calls))
    extraction.extract_invoice(products, xlsx(PO_ROWS), "po.xlsx", None, reader="gemini")
    assert calls and calls[0][2] == "sheet" and "ROLLER LOWER ASSY" in calls[0][3]


def test_damaged_spreadsheet(products):
    with pytest.raises(ExtractionError, match="could not be opened"):
        extraction.extract_invoice(products, b"PK\x03\x04 not really a zip", "bad.xlsx", None, reader="free")
