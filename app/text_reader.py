"""Free, offline reader for items typed in an email (no AI, no API key).

Reads two kinds of email text:
  1. Tables (the Supplier Hub sends table rows as "1 | BEARING | 06040-06208 | 2"; tab-separated
     rows pasted from Excel work too). With a header row (Part No / Description / Qty / Rate /
     Amount) the columns are read by name; without one, the part number, quantity and price are
     recognised in each row.
  2. Lines such as "5D9344 seal 10 pcs @ 2.36" or "Part No 140-30-16220 Qty 2 Rate 250".
     A line counts as an item when it has a part number from your product list, or a
     part-number-like code together with a quantity or a price.
  3. Labelled items, as purchase-order portals send them (THR-03082, G R Infraprojects / Ivalua):
     "Item Description: - SPROCKET SEGMENT(47680438)-CASE - Item Price: - 8700 - Item Quantity: - 5"
     repeated for each item, often on one line. A part number in brackets is taken as the part number.
The document type (purchase order / enquiry), the PO number (SAP Order ID, PO No) and the sender's
company (from the signature) are read too.

Signatures, phone numbers, addresses and GST numbers are ignored. The result has the same shape
as the PDF readers, so it is matched to the product list the same way.
"""

from __future__ import annotations

import re

from app.extraction import InvoiceExtraction, LineItem
from app.pdf_reader import (UNITS, Catalog, _good_header, _looks_like_part_number, _row_to_item, find_currency,
                            find_date, find_doc_number, map_header, parse_number, pick_part_number)

_SEP = re.compile(r"\s*[|\t]\s*")
_SKIP_LINE = re.compile(
    r"\b(tel|phone|ph|mob|mobile|fax|whatsapp|skype|gstin?|pan|cin|pin\s*code|e-?mail|regards|thanks|"
    r"address|website|www|bank|a/?c\s*no|ifsc|account)\b|\+\d{1,3}[\s-]?\d{2,}[\s-]?\d{3,}|\S@[A-Za-z][\w-]*\.[A-Za-z]|https?://",
    re.I,
)
_QTY = re.compile(
    r"(?:qty|quantity|qnty)\.?\s*[:\-=]?\s*(\d+(?:\.\d+)?)|"
    r"(\d+(?:\.\d+)?)\s*(?:nos?|pcs?|pieces?|sets?|units?|ea|each|kits?|pairs?|mtrs?)\b|"
    r"(?<![\w.])[x×*]\s*(\d+(?:\.\d+)?)\b",
    re.I,
)  # (kgs is a weight, not a quantity: "USD80.00/pcs, 39KGS")
_RATE = re.compile(
    r"(?:@|\brate\b|\bprice\b|\bunit\s*price\b|\brs\.?|\b(?:inr|usd|eur)|\$|₹|€)\s*[:\-=]?\s*(\d[\d,]*(?:\.\d+)?)",
    re.I,
)
_SMALL_INT = re.compile(r"^\d{1,5}(\.0+)?$")
# Machine models are not part numbers: JCB345 / JS345, PC200-8, D85ESS-2, EC480, ZX370, CAT 320D ...
MACHINE_MODEL = re.compile(
    r"\b(?:(?:JCB|JS|PC|EC|EX|ZX|SK|HD|SY|XE|LG|BD|BL|GD|WA|TH|CAT)\s?-?|[DR]-?)\d{2,4}[A-Z]{0,4}(?:-\d{1,2})?\b",
    re.I,
)  # (a lone D / R needs no space: "D85ESS-2", "R210", but not "PIN D 20" or "O RING R 12")
_ITEM_HINT = re.compile(
    _QTY.pattern + "|" + _RATE.pattern + r"|\||\b(?:rates?|prices?|quot\w*|qty|quantity|rfq|enquiry|inquiry|order)\b",
    re.I,
)


def might_have_items(text: str) -> bool:
    """A quantity, a price or a table somewhere: worth asking the AI when the free reader found nothing.
    ("Thanks, noted. Ph +91 98765 43210" is not.)"""
    return bool(_ITEM_HINT.search(text or ""))


def _models(text: str) -> set[str]:
    return {m.group(0) for m in MACHINE_MODEL.finditer(text or "")}


def _is_model(token: str) -> bool:
    return bool(MACHINE_MODEL.fullmatch((token or "").strip()))


def _cells(line: str) -> list[str]:
    cells = [c.strip() for c in _SEP.split(line.strip().strip("|"))]
    while cells and not cells[-1]:
        cells.pop()
    return cells


def _table_rows(lines: list[str]) -> list[list[str]]:
    return [c for c in (_cells(l) for l in lines if "|" in l or "\t" in l) if len(c) >= 2]


def _row_without_header(cells: list[str], catalog: Catalog) -> LineItem | None:
    """'1 | BEARING | 06040-06208 | 2 | 250' -> part 06040-06208, qty 2, rate 250."""
    part_i = next((i for i, c in enumerate(cells) if catalog.find(c)), None)
    if part_i is None:
        part_i = next((i for i, c in enumerate(cells) if _looks_like_part_number(c) and not _SMALL_INT.match(c)
                       and len(c) >= 5 and not _is_model(c)), None)  # fmt: skip
    if part_i is None:
        return None
    numbers = [parse_number(c) for c in cells[part_i + 1 :]]
    numbers = [n for n in numbers if n is not None]
    qty = next((n for n in numbers if n == int(n) and 0 < n <= 100000), None)
    rest = numbers[numbers.index(qty) + 1 :] if qty is not None else numbers
    rate = rest[0] if rest else None
    amount = rest[1] if len(rest) > 1 else None
    words = [c for i, c in enumerate(cells) if i != part_i and parse_number(c) is None and c.lower() not in UNITS]
    unit = next((c for c in cells if c.lower().strip(".") in UNITS), None)
    if qty is None and rate is None:
        return None
    return LineItem(part_number=cells[part_i], description=" ".join(words) or None, quantity=qty, unit=unit,
                    rate=rate, amount=amount)  # fmt: skip


def read_tables(lines: list[str], catalog: Catalog) -> list[LineItem]:
    items, mapping = [], None
    for cells in _table_rows(lines):
        m = map_header(cells)
        if _good_header(m):
            mapping = m
            continue
        item = _row_to_item(cells, mapping, catalog) if mapping else _row_without_header(cells, catalog)
        if item:
            items.append(item)
    return items


def _first(regex, text):
    m = regex.search(text)
    if not m:
        return None
    return parse_number(next(g for g in m.groups() if g))


def read_free_lines(lines: list[str], catalog: Catalog) -> list[LineItem]:
    items = []
    for line in lines:
        if "|" in line or "\t" in line or _SKIP_LINE.search(line):
            continue
        qty, rate = _first(_QTY, line), _first(_RATE, line)
        numbers = {str(int(n)) if n == int(n) else str(n) for n in (qty, rate) if n is not None}
        # look for the part number without the price and quantity ("USD80.00/pcs" is not a part number)
        rest = _RATE.sub(" ", _QTY.sub(" ", line))
        part, known = pick_part_number(rest, catalog, exclude=numbers | _models(line))
        if part and not known and qty is None and rate is None:
            continue
        if not part:
            # An item written without a part number ("1 JCB345 CARRIER ROLLER ASSY 24 NOS."): kept when it
            # has a quantity or a price and real words; "Find part numbers" can look the number up later.
            words = [w for w in re.findall(r"[A-Za-z]{3,}", line) if w.lower() not in UNITS]
            if (qty is None and rate is None) or len(words) < 2:
                continue
        desc = re.sub(re.escape(part), " ", line) if part else line
        desc = _QTY.sub(" ", _RATE.sub(" ", desc))
        desc = re.sub(r"^\s*\d+[.)]?\s+", "", desc)  # serial number
        desc = re.sub(r"(?i)\b(part\s*no|p/?n|qty|rate|price|for\s+this|is|per)\b\.?\s*[:\-]?|/\s*pcs?\b|\d+\s*kgs?\b",
                      " ", desc)  # fmt: skip
        desc = re.sub(r"[\s\-:,;.]+", " ", desc).strip() or None
        unit = next((t for t in re.findall(r"[A-Za-z]+", line) if t.lower() in UNITS), None)
        items.append(LineItem(part_number=part, description=desc, quantity=qty, unit=unit, rate=rate, amount=None))
    return items


# --- 3. labelled items: "Item Description: - X - Item Price: - 8700 - Item Quantity: - 5" -------------
# (purchase-order portals such as Ivalua / SAP Ariba write every item this way, often all on one line)
_LABEL_KINDS = {
    "description": r"(?:item|material|product|article)\s*(?:description|name)|description|desc",
    "part": r"(?:part|item|material|article|product)\s*(?:no|number|code|#)|p/?n|oem\s*(?:no|number)?",
    "quantity": r"(?:item\s*|order(?:ed)?\s*|req(?:uired)?\.?\s*)?(?:quantity|qty)",
    "rate": r"(?:item\s*|unit\s*|net\s*|basic\s*)?(?:price|rate)",
    "unit": r"uom|unit\s*of\s*measure",
    "amount": r"(?:line\s*|item\s*|total\s*|net\s*)?amount",
}
_LABEL = re.compile(
    r"(?<![A-Za-z])(?:" + "|".join(f"(?P<{k}>{p})" for k, p in _LABEL_KINDS.items()) + r")\.?\s*:\s*-?\s*", re.I
)
_FIRST_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_CODE_IN_BRACKETS = re.compile(r"\(\s*([A-Za-z0-9][A-Za-z0-9\-./]*\d[A-Za-z0-9\-./]*)\s*\)")


def _number(value: str) -> float | None:
    m = _FIRST_NUMBER.search(value or "")
    return parse_number(m.group(0)) if m else None


def read_labelled_items(text: str, catalog: Catalog) -> list[LineItem]:
    """Items written as 'Label: value' pairs; a label seen again starts the next item."""
    found = []  # (kind, value)
    matches = list(_LABEL.finditer(text or ""))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        value = text[m.end() : end].split("\n")[0].strip(" -|;,\t")
        found.append((m.lastgroup, value))
    groups, cur = [], {}
    for kind, value in found:
        if kind in cur:
            groups.append(cur)
            cur = {}
        cur[kind] = value
    groups.append(cur)
    items = []
    for g in groups:
        desc, part = g.get("description") or None, g.get("part") or None
        qty, rate = _number(g.get("quantity")), _number(g.get("rate"))
        if not (desc or part) or (qty is None and rate is None):
            continue
        if not part and desc:
            m = _CODE_IN_BRACKETS.search(desc)  # "SPROCKET SEGMENT(47680438)-CASE"
            if m:
                part = m.group(1)
                head, tail = desc[: m.start()].strip(), desc[m.end() :].strip(" -")
                desc = f"{head} - {tail}" if tail else head  # "SPROCKET SEGMENT - CASE"
            else:
                known_part, known = pick_part_number(desc, catalog, exclude=_models(desc))
                part = known_part if known else None  # only a number from your list; else "Find part numbers"
        desc = re.sub(r"\s+", " ", desc or "").strip(" -") or None
        unit = (g.get("unit") or "").strip() or None
        amount = _number(g.get("amount"))
        items.append(LineItem(part_number=part, description=desc, quantity=qty, unit=unit, rate=rate,
                              amount=amount if amount is not None else (round(qty * rate, 2) if qty and rate else None)))  # fmt: skip
    return items


# --- the document: purchase order or enquiry, its number, who sent it -------------------------------
_ORDER_WORDS = re.compile(r"purchase\s*order|\bp\.?\s?o\.?\b(?!\s*box)|\b(?:sap\s*)?order\s*(?:id|no|number|#)|"
                          r"order\s*confirmation|work\s*order", re.I)  # fmt: skip
_ENQUIRY_WORDS = re.compile(r"quot|\brfq\b|enq|inq|request\s*for|\bprice\b|\brates?\b", re.I)
_ORDER_NO = [  # the PO number first; a portal's own order id only when nothing else is given
    re.compile(r"(?:sap\s*order\s*(?:id|no|number)|p\.?\s?o\.?\s*(?:no|number|#)|purchase\s*order\s*(?:no|number|#|id))"
               r"[\s.:|#\-]*([A-Za-z0-9][A-Za-z0-9/\-]*\d[A-Za-z0-9/\-]*)", re.I),  # fmt: skip
    re.compile(r"\border\s*(?:id|no|number|#)[\s.:|#\-]*([A-Za-z0-9][A-Za-z0-9/\-]*\d[A-Za-z0-9/\-]*)", re.I),
]
_COMPANY = re.compile(r"\b(?:ltd|limited|pvt|private|llp|inc|corporation|corp|company|industries|enterprises|"
                      r"infra\w*|engineering|constructions?|projects)\b\.?", re.I)  # fmt: skip


def text_document_type(text: str) -> str:
    if _ORDER_WORDS.search(text or ""):
        return "purchase_order"
    return "quotation" if _ENQUIRY_WORDS.search(text or "") else "other"


def find_order_number(text: str, lines: list[str]) -> str | None:
    for regex in _ORDER_NO:
        m = regex.search(text or "")
        if m:
            return m.group(1)
    return find_doc_number(lines)


def company_from_signature(lines: list[str], own: str | None) -> str | None:
    """'Regards,' / 'G R Infraprojects Limited' -> the sender's company (not your own)."""
    own_key = re.sub(r"[^a-z]", "", (own or "").lower())
    for i, line in enumerate(lines):
        if re.search(r"\b(regards|thanks|thank\s*you|sincerely|yours)\b", line, re.I):
            for cand in lines[i + 1 : i + 5]:
                c = cand.strip(" ,.-")
                if _COMPANY.search(c) and len(c) <= 80 and not re.search(r"\d{4,}|@|https?:", c):
                    if own_key and re.sub(r"[^a-z]", "", c.lower()).startswith(own_key[:12]):
                        continue
                    return c
    return None


def read_email_text(conn, text: str) -> InvoiceExtraction:
    from app.config import get_settings

    catalog = Catalog.load(conn)
    lines = [l for l in (text or "").splitlines() if l.strip()]
    labelled = read_labelled_items(text or "", catalog)
    if labelled:  # those lines are read; the line reader would see them as jumbled or half items
        lines_for_free = [l for l in lines if not _LABEL.search(l)]
    else:
        lines_for_free = lines
    items = labelled + read_tables(lines_for_free, catalog) + read_free_lines(lines_for_free, catalog)
    seen, unique = set(), []
    for it in items:  # a line can be found both ways
        key = (it.part_number or (it.description or "").lower(), it.quantity)
        if key not in seen:
            seen.add(key)
            unique.append(it)
    warnings = ["Read by AEE Agent: please check every part number and quantity."]
    if not unique:
        warnings.append("No item lines found in the email text.")
    for i, it in enumerate(unique, 1):
        if it.quantity is None:
            warnings.append(f"Line {i}: quantity not found.")
    return InvoiceExtraction(
        document_type=text_document_type(text),
        company_name=company_from_signature(lines, get_settings().own_company_name), buyer_name=None,
        invoice_number=find_order_number(text, lines), invoice_date=find_date(lines),
        currency=find_currency(text or ""), total_amount=None, line_items=unique, warnings=warnings,
    )  # fmt: skip
