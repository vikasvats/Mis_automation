"""AEE Agent for spreadsheets: a customer's PO / enquiry / quotation sent as Excel (.xlsx, .xls) or CSV.

Free and offline, like the PDF reader, and it uses the same table rules: the header row is found by
its names (Part No., Description, Qty, Rate, Amount ...), then each row under it is one item. The
document number, date, company and totals are looked for in the cells above and below the table.

Formulas are read as the values Excel last saved. Nothing in the file is changed.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import re
from typing import Any

from app.config import get_settings
from app.extraction import ExtractionError, InvoiceExtraction
from app.pdf_reader import (_GSTIN, Catalog, document_type, find_company, find_currency, find_date, find_doc_number,
                            find_subtotal, find_total, items_from_tables)

log = logging.getLogger("sheet_reader")

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
XLS_TYPE = "application/vnd.ms-excel"
CSV_TYPE = "text/csv"
SHEET_TYPES = (XLSX_TYPE, XLS_TYPE, CSV_TYPE)
MAX_ROWS = 5000      # per sheet: an order is never longer; stops a huge export from hanging the page
MAX_COLS = 60


def _value(v: Any) -> Any:
    """Excel dates as 19.11.2026 (day first, like the documents); whole numbers without '.0'."""
    if isinstance(v, (dt.datetime, dt.date)):
        return v.strftime("%d.%m.%Y")
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str):
        return v.strip()
    return v


def _trim(rows: list[list[Any]]) -> list[list[Any]]:
    """Drop empty rows and the empty columns on the right."""
    rows = [[_value(c) for c in r[:MAX_COLS]] for r in rows[:MAX_ROWS]]
    rows = [r for r in rows if any(c not in (None, "") for c in r)]
    width = max((max((i + 1 for i, c in enumerate(r) if c not in (None, "")), default=0) for r in rows), default=0)
    return [(r + [None] * width)[:width] for r in rows]


def read_sheets(data: bytes, media_type: str) -> list[tuple[str, list[list[Any]]]]:
    """[(sheet name, rows)] of every visible sheet that has data."""
    try:
        if media_type == XLSX_TYPE:
            import openpyxl

            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            out = [(ws.title, _trim([list(r) for r in ws.iter_rows(max_row=MAX_ROWS, max_col=MAX_COLS,
                                                                    values_only=True)]))
                   for ws in wb.worksheets if ws.sheet_state == "visible"]
            wb.close()
        elif media_type == XLS_TYPE:
            import xlrd

            book = xlrd.open_workbook(file_contents=data)
            out = []
            for sh in book.sheets():
                if sh.visibility != 0:
                    continue
                rows = []
                for r in range(min(sh.nrows, MAX_ROWS)):
                    row = []
                    for c in range(min(sh.ncols, MAX_COLS)):
                        cell = sh.cell(r, c)
                        v = cell.value
                        if cell.ctype == xlrd.XL_CELL_DATE:
                            v = xlrd.xldate.xldate_as_datetime(v, book.datemode)
                        row.append(v)
                    rows.append(row)
                out.append((sh.name, _trim(rows)))
        else:
            text = _decode(data)
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t") if text.strip() else csv.excel
            out = [("CSV", _trim(list(csv.reader(io.StringIO(text), dialect))))]
    except ExtractionError:
        raise
    except Exception as exc:
        raise ExtractionError("This spreadsheet could not be opened. It may be damaged or password-protected. "
                              "Save it again in Excel (.xlsx) and upload that.", 422) from exc
    return [(name, rows) for name, rows in out if rows]


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _line(row: list[Any]) -> str:
    return "  ".join(str(c) for c in row if c not in (None, ""))


def sheet_text(sheets: list[tuple[str, list[list[Any]]]]) -> str:
    """The sheets as plain tab-separated text, for Gemini when AEE Agent finds no item table."""
    parts = []
    for name, rows in sheets:
        parts.append(f"### Sheet: {name}")
        parts += ["\t".join("" if c is None else str(c) for c in r) for r in rows]
    return "\n".join(parts)


def read_spreadsheet(conn, data: bytes, media_type: str) -> tuple[InvoiceExtraction, dict[str, Any], str]:
    """Returns the extraction, extra info (method, other party's GSTIN) and the sheet text (for Gemini)."""
    sheets = read_sheets(data, media_type)
    if not sheets:
        raise ExtractionError("This spreadsheet is empty.", 422)
    settings = get_settings()
    items = items_from_tables([rows for _, rows in sheets], Catalog.load(conn))

    lines = [ln for _, rows in sheets for ln in (_line(r) for r in rows) if ln]
    full = "\n".join(lines)
    doc_type = document_type(full)
    issuer, buyer = find_company(lines[:40], settings.own_company_name)
    if doc_type == "purchase_order":
        buyer = issuer   # on a PO the issuer is the buyer (your client)
    own_gst = (settings.own_gstin or "").upper()
    gstins = [g for g in dict.fromkeys(_GSTIN.findall(full.upper())) if g != own_gst]

    warnings = []
    if not items:
        warnings.append("No item table found in this spreadsheet (a header row with Part No. / Description and "
                        "Qty / Rate / Amount).")
    for i, it in enumerate(items, 1):
        if it.quantity is None:
            warnings.append(f"Line {i}: quantity not found.")
        if not it.part_number:
            warnings.append(f"Line {i}: no part number found, matched by description.")
    extraction = InvoiceExtraction(
        document_type=doc_type, company_name=issuer, buyer_name=buyer,
        invoice_number=find_doc_number(lines), invoice_date=find_date(lines), currency=find_currency(full),
        total_amount=find_total(lines), subtotal=find_subtotal(lines), line_items=items, warnings=warnings,
    )
    log.info("local sheet read: type=%s sheets=%d items=%d", doc_type, len(sheets), len(items))
    return extraction, {"method": "local_sheet", "supplier_gstin": gstins[0] if gstins else None}, sheet_text(sheets)
