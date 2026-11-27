"""Free, offline reader for digital PDFs: invoices, purchase orders, quotations (no AI, no API key).

How it works:
  1. pdfplumber pulls the text and tables out of the PDF.
  2. Item table: a table whose header has columns like Part No / Description / Qty / Rate /
     Amount is read column by column. If priced tables exist, unpriced ones (e.g. a
     "Delivery Schedule" repeating the items) are ignored so lines aren't doubled.
  3. The part number is taken from a Part No column, or found inside the description
     (after "OEM:", "REF:", a dash, or a brand prefix like VOE). Known part numbers from
     your product list win; unknown ones are still extracted so they show as "not found".
  4. A client material code printed above the description (their SKU) is kept separately.
  5. No usable table: text lines containing known part numbers are read instead.
  6. Header fields (type, other party's name, number, date, GSTIN, total) come from text
     patterns. Your own company (OWN_COMPANY_NAME / OWN_GSTIN) is skipped.

Scanned PDFs and photos contain no text and can't be read this way (they need OCR).
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field
from itertools import permutations
from typing import Any

from app.config import get_settings
from app.extraction import ExtractionError, InvoiceExtraction, LineItem, NoTextInPdf
from app.utils import clean_text, normalize_part_number, prefix_variants

log = logging.getLogger("pdf_reader")

# --------------------------------------------------------------------------- #
# Numbers                                                                      #
# --------------------------------------------------------------------------- #

_NUM = re.compile(r"^-?\d{1,3}(?:,\d{2,3})*(?:\.\d+)?$|^-?\d+(?:\.\d+)?$")
UNITS = {"nos", "no", "pcs", "pc", "piece", "pieces", "set", "sets", "pair", "pairs", "kit", "kits", "mtr", "mtrs",
         "m", "kg", "kgs", "ltr", "ltrs", "l", "each", "ea", "unit", "units", "box", "roll", "rolls", "pkt", "nr"}


def parse_number(text: Any) -> float | None:
    """'1,25,000.50' / '₹ 250' / 'Rs. 99.00' -> float. None if not a plain number."""
    if text is None:
        return None
    s = str(text).strip().replace("₹", "").replace("₹", "")
    s = re.sub(r"^(rs\.?|inr)\s*", "", s, flags=re.I).strip().rstrip("/-").strip()
    if not _NUM.match(s):
        return None
    return float(s.replace(",", ""))


def parse_quantity(text: Any) -> tuple[float | None, str | None]:
    """'2 Nos' / '2.000 PCS' / '3' -> (2.0, 'Nos')."""
    s = clean_text(text)
    if not s:
        return None, None
    m = re.match(r"^\s*([\d,]+(?:\.\d+)?)\s*([A-Za-z.]+)?\s*$", s)
    if not m:
        return None, None
    unit = m.group(2).strip(".") if m.group(2) else None
    return parse_number(m.group(1)), unit


# --------------------------------------------------------------------------- #
# Part numbers                                                                 #
# --------------------------------------------------------------------------- #

@dataclass
class Catalog:
    """Your active product list, indexed for spotting part numbers in text."""
    lookup: dict[str, str] = field(default_factory=dict)   # variant key -> part_number as in your list
    skus: dict[str, str] = field(default_factory=dict)     # SKU -> part_number
    prefixes: tuple[str, ...] = ("VOE",)

    @classmethod
    def load(cls, conn, prefixes: tuple[str, ...] | None = None) -> "Catalog":
        cat = cls(prefixes=prefixes if prefixes is not None else get_settings().part_number_prefixes)
        with conn.cursor() as cur:
            cur.execute("SELECT part_number, part_number_norm, sku, extra->>'REPL. NO.' AS repl FROM products WHERE is_active")
            rows = cur.fetchall()
            for r in rows:
                pn, norm = r["part_number"], r["part_number_norm"]
                if not norm:  # an item without a part number (known by SKU only): nothing to spot in text
                    continue
                cat.lookup.setdefault(norm, pn)
                head = normalize_part_number(pn.split(".")[0])     # "9J5498.CTP" also known as "9J5498"
                if head and head != norm:
                    cat.lookup.setdefault(head, pn)
                for p in cat.prefixes:                             # "VOE24040481" also known as "24040481"
                    if norm.startswith(p) and len(norm) > len(p) + 3:
                        cat.lookup.setdefault(norm[len(p):], pn)
                if r["sku"]:
                    cat.skus[r["sku"].upper()] = pn
            # Replacement numbers (REPL. NO.) are known numbers too ("ADOPTER TIP - 6I6355": 6I6355 may only be
            # written in some product's REPL. NO.). They are kept as written; the search finds the product.
            from app.search import split_replacements  # local import avoids a circular import
            for r in rows:
                for piece in split_replacements(r["repl"]):
                    n = normalize_part_number(piece)
                    if n and len(n) >= 5 and any(ch.isdigit() for ch in n):
                        cat.lookup.setdefault(n, piece)
        return cat

    def variants(self, norm: str) -> list[str]:
        return prefix_variants(norm, self.prefixes)

    def find(self, token: str) -> str | None:
        """Your part number for this token (exact / without make suffix / with or without VOE), else None."""
        norm = normalize_part_number(token)
        if not norm or len(norm) < 5 or not any(c.isdigit() for c in norm):
            return None
        for v in self.variants(norm):
            if v in self.lookup:
                return self.lookup[v]
        return None


_SPLIT = re.compile(r"[\s,;:()\[\]{}|]+")
_LABEL = re.compile(r"^(oem|ref|p/?n|part|partno|part\s*no|pno|cat|catalog)\.?$", re.I)
_WORD_DASH = re.compile(r"^[A-Za-z]{3,}-(.+)$")          # "ROLLER-14743649" -> "14743649"
_DATEISH = re.compile(r"^\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}$")


def _tokens(text: str) -> list[str]:
    out = []
    for tok in _SPLIT.split(text):
        tok = tok.strip(":*#'\".-")
        if not tok:
            continue
        m = _WORD_DASH.match(tok)
        out.append(m.group(1) if m and any(c.isdigit() for c in m.group(1)) else tok)
    return out


def _digits(s: str) -> int:
    return sum(c.isdigit() for c in s)


def pick_part_number(text: str | None, catalog: Catalog, exclude: set[str] = frozenset()) -> tuple[str | None, bool]:
    """Find the part number inside free text. Returns (part_number, known_in_your_list).

    1. A token that is in your product list wins. It is returned exactly as printed; choosing between
       similar products (e.g. two makes of 9J5498) is left to the search / your click.
    2. Otherwise the most part-number-like token: after OEM:/REF:/P/N, starts with a brand
       prefix (VOE), has 5+ digits; later in the text scores higher (part numbers usually follow
       the name). Tokens in `exclude` (client code, HSN) and dates are ignored.
    """
    if not text:
        return None, False
    toks = _tokens(text)
    excl = {normalize_part_number(e) for e in exclude if e}
    for tok in toks:
        if normalize_part_number(tok) in excl:
            continue
        if catalog.find(tok):
            return tok, True
    best, best_score = None, 0.0
    for i, tok in enumerate(toks):
        norm = normalize_part_number(tok) or ""
        if norm in excl or _DATEISH.match(tok) or len(norm) < 5:
            continue
        d = _digits(norm)
        if d < 5 and not (d >= 3 and len(norm) >= 6 and any(c.isalpha() for c in norm)):
            continue
        score = d + 0.1 * i
        if i > 0 and _LABEL.match(toks[i - 1]):
            score += 3
        if any(norm.startswith(p) for p in catalog.prefixes):
            score += 2
        if score > best_score:
            best, best_score = tok, score
    return best, False


def _looks_like_part_number(tok: str) -> bool:
    norm = normalize_part_number(tok) or ""
    return len(norm) >= 4 and any(c.isdigit() for c in norm)


# --------------------------------------------------------------------------- #
# Item tables                                                                  #
# --------------------------------------------------------------------------- #

IGNORE_COLUMN = re.compile(r"hsn|sac|gst|tax\s*%|tax rate|disc|%|^s\s*no|^sr\s*no|^sl\s*no|^sl$|^item no$|"
                           r"delivery|due date|^date", re.I)
_COL_RULES: list[tuple[str, re.Pattern]] = [
    ("sku", re.compile(r"^sku(\s*(code|no))?$", re.I)),               # our own SKU (e.g. on AEE quotations)
    ("description", re.compile(r"desc|particular", re.I)),           # "Material Code & Description" is a description
    ("make", re.compile(r"^(make|brand|make\s*/\s*brand|brand\s*/\s*make|mfg|manufacturer|oem\s*/\s*make)$", re.I)),
    ("part_number", re.compile(r"\bpart\b|p/n|item code|product code|code no|cat(alog)?\s*no", re.I)),
    ("client_code", re.compile(r"material code|customer code|buyer code|client code|mat\.? code", re.I)),
    ("rate", re.compile(r"unit price|rate|price", re.I)),
    ("quantity", re.compile(r"\bqty\b|quantity|qnty|\bquan", re.I)),
    ("amount", re.compile(r"amount|taxable value|\bvalue\b|\btotal\b", re.I)),
    ("unit", re.compile(r"\buom\b|\bunit\b|\bper\b", re.I)),
    ("description", re.compile(r"goods|\bitem\b|product|material|\bname\b", re.I)),
]
SKIP_ROW = re.compile(r"\b(sub\s*total|total|cgst|sgst|igst|gst|freight|round(ing)?\s*off|discount|packing|"
                      r"forwarding|tcs|transport|insurance|less)\b", re.I)


def _cell(v: Any) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def map_header(row: list[Any]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for i, raw in enumerate(row):
        h = re.sub(r"\s+", " ", _cell(raw).lower().replace(".", " ")).strip()
        if not h or (IGNORE_COLUMN.search(h) and "taxable" not in h and "desc" not in h):
            continue
        for fld, rx in _COL_RULES:
            if fld not in mapping and rx.search(h):
                mapping[fld] = i
                break
    return mapping


def _good_header(m: dict[str, int]) -> bool:
    return bool({"quantity", "rate", "amount"} & m.keys()) and bool({"part_number", "description"} & m.keys())


def read_tables(pdf, catalog: Catalog) -> list[LineItem]:
    return items_from_tables((t for page in pdf.pages for t in page.extract_tables()), catalog)


def items_from_tables(tables, catalog: Catalog) -> list[LineItem]:
    """Item lines from tables (lists of rows): from a PDF, or the sheets of an Excel / CSV file."""
    priced: list[LineItem] = []
    unpriced: list[LineItem] = []
    mapping: dict[str, int] | None = None
    ncols = 0
    for table in tables:
        if not table:
            continue
        # A table can hold several sections (items, totals, terms, delivery schedule):
        # re-detect the header on every row and read rows under the latest header.
        if mapping is not None and len(table[0]) != ncols:
            mapping = None                              # different layout: old header doesn't apply
        for row in table:
            m = map_header(row)
            if _good_header(m):
                mapping, ncols = m, len(row)
                continue
            if mapping is None:
                continue
            item = _row_to_item(row, mapping, catalog)
            if item:
                (priced if {"rate", "amount"} & mapping.keys() else unpriced).append(item)
    return priced or unpriced


def _split_client_code(raw_desc: str, catalog: Catalog) -> tuple[str | None, str]:
    """'1300044516\\nTRACK LINK LH - 14733931' -> ('1300044516', 'TRACK LINK LH - 14733931')."""
    lines = [ln.strip() for ln in str(raw_desc or "").split("\n") if ln.strip()]
    if len(lines) >= 2 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-/.]{3,}", lines[0]) and _digits(lines[0]) >= 4 \
            and not catalog.find(lines[0]):
        return lines[0], " ".join(lines[1:])
    return None, " ".join(lines)


def _row_to_item(row: list[Any], m: dict[str, int], catalog: Catalog) -> LineItem | None:
    def get(f: str, raw: bool = False) -> str:
        if f not in m or m[f] >= len(row):
            return ""
        return str(row[m[f]] or "") if raw else _cell(row[m[f]])

    client_code = get("client_code") or None
    code_in_desc, desc = _split_client_code(get("description", raw=True), catalog)
    client_code = client_code or code_in_desc
    desc = re.sub(r"\s+", " ", desc).strip()
    part_cell = get("part_number")
    qty, unit = parse_quantity(get("quantity"))
    unit = get("unit") or unit
    rate, amount = parse_number(get("rate")), parse_number(get("amount"))
    if qty is None:
        qty = _spilled_qty(get("quantity"), rate, amount)
    sku = _sku_in_row(row, m, catalog)
    if sku:
        # Text that spilled out of its cell can mix into the part number ("R1i7g5h-t70-21136B" = "Right" +
        # "175-70-21136B"): with the SKU known, its own part number is used if it is hidden, in order, inside.
        own = catalog.skus.get(sku.upper())
        if own and part_cell and not catalog.find(part_cell) and _is_subsequence(
                normalize_part_number(own), normalize_part_number(part_cell)):
            part_cell = own
    if not (desc or part_cell or sku) or (qty is None and rate is None):
        return None  # an item line has a qty or a rate; a row with only an amount is a ledger / total line
    exclude = {client_code} if client_code else set()
    if part_cell:
        if catalog.find(part_cell):
            part = part_cell
        else:
            # The column may hold the buyer's own code ("Item Code 3183000081" on APCO's PO) while the real
            # part number is in the description ("TIP LONG - 1U3352"). Only a number that IS in your list
            # replaces it; the column's code is kept as the client code.
            in_desc, known = pick_part_number(desc, catalog, exclude | {part_cell})
            if in_desc and known:
                part, client_code = in_desc, client_code or part_cell
            else:
                part = part_cell if _looks_like_part_number(part_cell) else None
    else:
        part, _known = pick_part_number(desc, catalog, exclude)
    if not part and not sku and SKIP_ROW.search(desc or " ".join(_cell(c) for c in row)):
        return None  # Total / CGST / Freight rows (a Total row can carry the total qty, so qty alone isn't enough)
    return LineItem(part_number=part, client_code=client_code, make=get("make") or None, description=desc or None,
                    quantity=qty, unit=unit or None, rate=rate, amount=amount, sku=sku)


_SKU_TOKEN = re.compile(r"AE\d{1,6}(?:\.[A-Z0-9]{1,6}){0,3}")


def _sku_in_row(row: list[Any], m: dict[str, int], catalog: Catalog) -> str | None:
    """The row's SKU, if it is one of yours. A long SKU can spill over its cell border in a PDF made from a
    sheet (HSN "84314930A" + SKU "E12013.W" + Qty "H 6"), so the SKU cell is read together with its
    neighbours. Only a SKU that exists in your list is accepted."""
    if "sku" not in m or m["sku"] >= len(row):
        return None
    i = m["sku"]
    own = _cell(row[i]).upper().replace(" ", "")
    if own in catalog.skus:
        return own
    joined = "".join(_cell(row[j]).upper().replace(" ", "|") for j in range(max(0, i - 1), min(len(row), i + 2)))
    for t in _SKU_TOKEN.finditer(joined.replace("|", "")):
        cand = t.group(0)
        while cand:                       # "AE12013.WH6" -> "AE12013.WH": shorten until it is a real SKU
            if cand in catalog.skus:
                return cand
            if "." in cand and cand[-1].isdigit() and not cand.rsplit(".", 1)[1].isdigit():
                cand = cand[:-1]
            elif "." in cand:
                cand = cand.rsplit(".", 1)[0]
            else:
                break
    return None


def _spilled_qty(cell: str, rate: float | None, amount: float | None) -> float | None:
    """Qty cell with letters spilled into it from the cell before ("H 6"): the number is used only when
    qty x rate gives the printed amount."""
    mm = re.fullmatch(r"\s*[A-Za-z.\-/]{1,4}\s*(\d+(?:\.\d+)?)\s*", cell or "")  # "H 6", "F11"
    if not mm or rate is None or amount is None:
        return None
    q = float(mm.group(1))
    return q if q > 0 and abs(q * rate - amount) <= max(1.0, 0.005 * abs(amount)) else None


def _is_subsequence(short: str, long: str) -> bool:
    it = iter(long)
    return bool(short) and all(ch in it for ch in short) and len(long) - len(short) <= 10


# --------------------------------------------------------------------------- #
# Fallback: text lines                                                         #
# --------------------------------------------------------------------------- #

def split_qty_rate_amount(numbers: list[float]) -> tuple[float | None, float | None, float | None]:
    """Pick qty, rate, amount from the numbers on a line using qty x rate = amount."""
    if not numbers:
        return None, None, None
    for a_idx in range(len(numbers) - 1, -1, -1):        # amount is usually the last
        amount = numbers[a_idx]
        rest = [n for i, n in enumerate(numbers) if i != a_idx]
        for q, r in permutations(rest, 2):
            if 0 < q <= 100000 and q == int(q) and abs(q * r - amount) <= max(1.0, 0.01 * amount):
                return q, r, amount
    first = numbers[0]
    qty = first if first == int(first) and 0 < first <= 10000 and len(numbers) > 1 else None
    return qty, None, numbers[-1] if len(numbers) > 1 else None


# "3 5D9344 SEAL CHN 3926909790 PCS 15 2.36 35.39 ART.8/1A": serial no., part no., description, then the
# numbers. Used for invoices whose item rows are printed without table borders (common on export invoices).
_ROW_START = re.compile(r"^\s*(\d{1,4})[.)]?\s+(\S+)\s+(.*)$")
_HS_CODE = re.compile(r"^\d{6,10}$")
_COUNTRY = re.compile(r"^[A-Z]{2,3}$")


def read_item_rows(text: str, catalog: Catalog) -> list[LineItem]:
    """Rows that start with a serial number and carry qty x rate = amount. The multiplication check
    is what makes a line an item, so addresses, packing notes and totals are not picked up."""
    items = []
    for line in text.splitlines():
        m = _ROW_START.match(line)
        if not m:
            continue
        first, rest = m.group(2), m.group(3)
        tokens = rest.split()
        numbers, words, unit = [], [], None
        for i, tok in enumerate(tokens):
            n = parse_number(tok)
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if _HS_CODE.match(tok) or (_COUNTRY.match(tok) and _HS_CODE.match(nxt)):
                continue                                   # HS code and "made in" country
            if n is not None:
                numbers.append(n)
            elif not numbers and tok.lower().strip(".") in UNITS and parse_number(nxt) is not None:
                unit = tok                                 # the unit sits right before the qty ("SEAL KIT ... PCS 31")
            elif not numbers:
                words.append(tok)                          # description = words before the first number
        qty, rate, amount = split_qty_rate_amount(numbers)
        if qty is None or rate is None or amount is None:
            continue
        if catalog.find(first) or _looks_like_part_number(first):
            part, desc = first, " ".join(words)
        else:
            desc = " ".join([first] + words)
            part, _known = pick_part_number(desc, catalog)
        items.append(LineItem(part_number=part, description=clean_text(desc) or None, quantity=qty, unit=unit,
                              rate=rate, amount=amount))
    return items


def _complete(items: list[LineItem]) -> int:
    """How many lines have a part number, qty and amount: used to pick the better reading."""
    return sum(1 for i in items if i.part_number and i.quantity is not None and i.amount is not None)


def read_lines(text: str, catalog: Catalog) -> list[LineItem]:
    items = []
    for line in text.splitlines():
        token = next((t for t in _tokens(line) if catalog.find(t)), None)
        if not token:
            continue
        rest = line.replace(token, " ")
        tokens = [t for t in rest.split() if t]
        numbers = [n for n in (parse_number(t) for t in tokens) if n is not None]
        qty, rate, amount = split_qty_rate_amount(numbers)
        unit = next((t for t in tokens if t.lower().strip(".") in UNITS), None)
        words = [t for t in tokens if parse_number(t) is None and t.lower().strip(".") not in UNITS]
        desc = clean_text(" ".join(w for w in words if not re.fullmatch(r"\d+[.)]?", w)))
        items.append(LineItem(part_number=token, description=desc, quantity=qty, unit=unit,
                              rate=rate, amount=amount))
    return items


# --------------------------------------------------------------------------- #
# Header fields                                                                #
# --------------------------------------------------------------------------- #

_DOC_LABEL = re.compile(r"purchase\s*ord(?:er)?\.?\s*(?:no|number|#)|\bp\.?\s*o\.?\s*(?:no|number|#)|"
                        r"(?:tax\s+)?invoice\s*(?:no|number|#)|inv\.?\s*(?:no|#)|bill\s*(?:no|number)|"
                        r"quotation\s*(?:no|number|#)|enquiry\s*(?:no|number|#)|rfq\s*(?:no|#)?|"
                        r"voucher\s*no|document\s*no", re.I)
_DOC_VALUE = re.compile(r"^[\s.:#\-]*([A-Za-z0-9][A-Za-z0-9/\-_.]*\d[A-Za-z0-9/\-_.]*)")
# 12-11-2026, 12/11/26, 12.11.2026 (month must be 1-12, same separator twice) or 14-Nov-2026, 14 November 2026
_DATE = re.compile(
    r"\b(\d{1,2}([-/.])(?:0?[1-9]|1[0-2])\2(?:\d{4}|\d{2})(?!\d)"
    r"|\d{1,2}[-/. ](?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?[-/., ]+(?:\d{4}|\d{2})(?!\d))",
    re.I)
_GSTIN = re.compile(r"\b(\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b")
_COMPANY_WORD = re.compile(r"\b(pvt|private|ltd|limited|llp|enterprises?|traders?|trading|industries|corporation|corp|"
                           r"company|co\.|agenc(?:y|ies)|motors|engineering|engineers|spares|services|sales|associates|"
                           r"sons|automobiles|hydraulics|machinery|solutions|impex|exports?|infrastructures?)\b", re.I)
_NOT_COMPANY = re.compile(r"^(tax\s+)?invoice|^purchase\s+order|^quotation|^original|^duplicate|^triplicate|"
                          r"e-?invoice|^irn|^ack|gstin|^page\s+\d|^dated?\b|^state|^pan\b|^cin\b|^phone|^tel|^mob|"
                          r"^e-?mail|^www\.|iso\s*\d|^vendor|^sub\s*:|^ref\s*:|^currency|^method\s+of|^payment|"
                          r"^delivery\s+terms|^vat\s+no", re.I)
_BUYER = re.compile(r"\b(buyer|bill\s*to|billed\s*to|consignee|ship\s*to|shipped\s*to|customer|sold\s*to)\b", re.I)
_TOTAL = re.compile(r"grand\s*total|total\s*amount|invoice\s*(?:total|value|amount)|net\s*(?:amount|payable)|"
                    r"amount\s*payable|order\s*value|^\s*total\b", re.I)
_CUT = re.compile(r"\s+(?:invoice\s*no|inv\.?\s*no|purchase\s*ord|dated?|e-?way|gstin|delivery\s*note|ack\s*no|irn)\b.*$",
                  re.I)


def _key(s: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def document_type(text: str) -> str:
    head = text[:1500].lower()
    if re.search(r"purchase\s*order", head):
        return "purchase_order"
    if re.search(r"quotation|enquiry|request\s*for\s*quot|\brfq\b", head) and "invoice" not in head:
        return "quotation"
    if "delivery challan" in head or "delivery note" in head:
        return "delivery_note"
    return "invoice"


def find_doc_number(lines: list[str]) -> str | None:
    for i, line in enumerate(lines):
        m = _DOC_LABEL.search(line)
        if not m:
            continue
        after = re.sub(r"^\s*(?:dated?|date)\b", "", line[m.end():], flags=re.I)
        v = _DOC_VALUE.match(after)
        if v and not _DATE.fullmatch(v.group(1)):
            return v.group(1).rstrip(".")
        if i + 1 < len(lines):                        # label on one line, value on the next (Tally layout)
            v = _DOC_VALUE.match(lines[i + 1])
            if v and not _DATE.fullmatch(v.group(1)):
                return v.group(1).rstrip(".")
    return None


find_invoice_number = find_doc_number  # backwards-compatible name


def find_date(lines: list[str]) -> str | None:
    for i, line in enumerate(lines):
        if re.search(r"\b(dated?|dt)\b", line, re.I):
            for candidate in (line, lines[i + 1] if i + 1 < len(lines) else ""):  # value may be on the next line
                if _DATE.search(candidate):
                    return _DATE.search(candidate).group(1)
    for line in lines:
        if _DATE.search(line):
            return _DATE.search(line).group(1)
    return None


def find_company(lines: list[str], own_name: str | None = None) -> tuple[str | None, str | None]:
    """(issuer name, buyer name). The issuer is the company-like line above the Buyer/Bill-to block.
    Lines containing your own company name are skipped."""
    own = _key(own_name)
    is_own = lambda s: bool(own) and own in _key(s)  # noqa: E731
    stop = next((i for i, line in enumerate(lines) if _BUYER.search(line)), len(lines))
    top = [_CUT.sub("", line).strip(" :-") for line in lines[:min(stop, 25)]]
    top = [t for t in top if t and not _NOT_COMPANY.search(t) and sum(c.isalpha() for c in t) >= 3 and not is_own(t)]
    issuer = next((t for t in top if _COMPANY_WORD.search(t)), top[0] if top else None)
    buyer = None
    for line in lines[stop:stop + 4]:
        name = _CUT.sub("", _BUYER.sub("", line)).strip(" :-()")
        name = re.sub(r"^m/s\.?\s*", "", name, flags=re.I).strip()
        if sum(c.isalpha() for c in name) >= 3 and not _NOT_COMPANY.search(name) and not is_own(name) \
                and not _DATE.search(name):                # "VEXT-2601997 05/11/2026 1 / 9" is not a name
            buyer = name
            break
    clean = lambda s: re.sub(r"^m/s\.?\s*", "", s, flags=re.I).strip() if s else None  # noqa: E731
    return clean(issuer), clean(buyer)


def find_currency(text: str) -> str | None:
    """INR for Indian bills; USD / EUR / GBP for import invoices (e.g. 'Currency USD', 'USD 11,540.77')."""
    if re.search(r"₹|\bINR\b|\bRs\.?|rupees", text, re.I):
        return "INR"
    m = re.search(r"\b(USD|EUR|GBP|AED|CNY|JPY)(?![A-Za-z])", text)  # written code beats a symbol; "USD80.00" too
    if m:
        return m.group(1)
    if "US$" in text:
        return "USD"
    return "EUR" if "€" in text else None


_SUBTOTAL = re.compile(r"sub\s*-?\s*total|total\s*(?:taxable|basic|assessable)|taxable\s*(?:value|amount)|"
                       r"basic\s*(?:amount|value)|total\s*before\s*tax|assessable\s*value", re.I)


def find_subtotal(lines: list[str]) -> float | None:
    """Products total before tax ("Sub Total 1,25,400.00", "Total Taxable Value 1,25,400"): the first number
    after the label. With several (an HSN summary has one per tax rate), the largest is the full total."""
    found = []
    for line in lines:
        m = _SUBTOTAL.search(line)
        if m:
            nums = [n for n in (parse_number(t) for t in line[m.end():].replace(":", " ").split()) if n is not None]
            if nums and nums[0] > 0:
                found.append(nums[0])
    return max(found) if found else None


def find_total(lines: list[str]) -> float | None:
    totals = []
    for line in lines:
        if _TOTAL.search(line) and "taxable" not in line.lower():
            nums = [n for n in (parse_number(t) for t in line.split()) if n is not None]
            if nums:
                totals.append(nums[-1])
    return max(totals) if totals else None


# --------------------------------------------------------------------------- #
# Entry point                                                                  #
# --------------------------------------------------------------------------- #

def read_pdf_invoice(conn, data: bytes) -> tuple[InvoiceExtraction, dict[str, Any]]:
    """Returns the extraction plus extra info (method, other party's GSTIN)."""
    import pdfplumber

    settings = get_settings()
    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as exc:
        raise ExtractionError("This PDF could not be opened. It may be damaged or password-protected.", 422) from exc

    with pdf:
        texts = [page.extract_text() or "" for page in pdf.pages]
        full = "\n".join(texts)
        if len(re.sub(r"\s", "", full)) < 20:
            raise NoTextInPdf(
                "This PDF has no readable text. It is probably a scan or photo. Ask for the original PDF "
                "(the one created by the billing/ERP software), or type the lines into Multiple search.", 422)
        catalog = Catalog.load(conn)
        items = read_tables(pdf, catalog)
        method = "table"
        rows = read_item_rows(full, catalog)
        if _complete(rows) > _complete(items):   # borderless item rows read better than the tables found
            items, method = rows, "rows"
        if not items:
            items = read_lines(full, catalog)
            method = "lines"

    lines = [line.strip() for line in full.splitlines() if line.strip()]
    first_page = [line.strip() for line in texts[0].splitlines() if line.strip()]
    doc_type = document_type(full)
    issuer, buyer = find_company(first_page, settings.own_company_name)
    own_gst = (settings.own_gstin or "").upper()
    gstins = [g for g in dict.fromkeys(_GSTIN.findall(full)) if g != own_gst]
    if doc_type == "purchase_order":
        buyer = issuer   # on a PO the issuer is the buyer (your client)

    warnings = []
    if method == "lines":
        warnings.append("No item table found. Only lines containing part numbers from your product list were read, "
                        "so unknown parts may be missing.")
    if not items:
        warnings.append("No product lines found in this PDF.")
    for i, it in enumerate(items, 1):
        if it.quantity is None:
            warnings.append(f"Line {i}: quantity not found.")
        if not it.part_number:
            warnings.append(f"Line {i}: no part number found, matched by description.")
    extraction = InvoiceExtraction(
        document_type=doc_type, company_name=issuer, buyer_name=buyer,
        invoice_number=find_doc_number(lines), invoice_date=find_date(lines),
        currency=find_currency(full),
        total_amount=find_total(lines), subtotal=find_subtotal(lines), line_items=items, warnings=warnings,
    )
    log.info("local pdf read: type=%s method=%s pages=%d items=%d", doc_type, method, len(texts), len(items))
    return extraction, {"method": f"local_{method}", "supplier_gstin": gstins[0] if gstins else None}
