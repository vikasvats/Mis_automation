"""Import purchase history (table import_history): the previous year's import register and the current
IMPORT IN tab, one row per sheet row. Read-only towards Google: the sheets are read through their CSV
export and never written.

    python -m app.import_history register --dry-run     # report only, nothing saved
    python -m app.import_history register --save        # save (keeps a frozen CSV copy first)
    python -m app.import_history import-in --dry-run | --save

Rules (the user's, 2026-11-21):
  * every cell is kept exactly as written (`raw`); cleaned values sit next to it; an unreadable value stays
    NULL and is explained in `problems`, never guessed
  * a row is linked to a product by the SKU written in the sheet, or else only when EXACTLY ONE product has
    that exact part number (never a sample piece); everything else waits for the user's approval
  * weight is per piece, in kg
  * saving the same source again replaces its rows (no duplicates)
"""

from __future__ import annotations

import argparse
import calendar
import csv
import io
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import requests
from psycopg.types.json import Jsonb

from app.config import get_settings
from app.utils import normalize_part_number, prefix_variants

BACKUP_DIR = Path(__file__).resolve().parents[2] / "Ims_automations_backups" / "history"


@dataclass(frozen=True)
class Source:
    name: str            # stored in import_history.source
    sheet_id: str
    gid: str
    columns: dict        # our field -> header in the sheet
    frozen: bool         # True: loaded once, the sheet is not needed afterwards (keep a CSV copy)


SOURCES = {
    "register": Source(
        name="FY2025-26 register", sheet_id="1_EKHQVUKTaRX90N50zOvm-vzrijCpgP2H75r361GE5Q", gid="166858654", frozen=True,
        columns={"sku": "SKU CODE", "month": "Month", "invoice_date": "Invoice Date", "invoice_no": "Invoice NO",
                 "supplier": "Supplier name", "description": "Description", "part_number": "Part No", "make": "Make",
                 "quantity": "QTY", "currency": "(Euro/USD/SGD)", "unit_price": "UNIT PRICE", "weight": "Weight",
                 "factor": "FACTOR", "inr_unit": "INR"}),
    "import-in": Source(
        name="IMPORT IN", sheet_id="18aogx3t0PRD8bcfPuE9OG8spj8V-LJX5Orcbt7MkWo0", gid="1289813831", frozen=False,
        columns={"sku": "SKU", "received_date": "Date", "quantity": "Quantity", "invoice_date": "Invoice Date",
                 "invoice_no": "Invoice No.", "part_number": "Part No.", "description": "Description", "make": "Make",
                 "location": "Location", "supplier": "Party Name", "unit_price": "Unit Price", "currency": "Currency",
                 "inr_unit": "INR-RS", "factor": "FACTOR", "boe_no": "BOE NO.", "weight": "WEIGHT"}),
}


# ---------- reading the sheet ----------
def fetch_csv(src: Source) -> str:
    r = requests.get(f"https://docs.google.com/spreadsheets/d/{src.sheet_id}/export",
                     params={"format": "csv", "gid": src.gid}, timeout=(10, 120))
    if r.status_code != 200 or "csv" not in r.headers.get("content-type", ""):
        raise RuntimeError(f"Could not read {src.name} (HTTP {r.status_code}). Is the sheet shared 'anyone with the link'?")
    r.encoding = "utf-8"
    return r.text


def _col_name(i: int) -> str:
    return chr(65 + i) if i < 26 else f"col {i + 1}"


# ---------- cleaning ----------
_NUM = re.compile(r"-?\d+(?:\.\d+)?")
_UNIT_WORDS = re.compile(r"(?i)\b(kgs?|kilograms?|pcs|nos)\b|[()]")


def clean_number(text: str, label: str, problems: list[str]) -> Decimal | None:
    """'$0.27' -> 0.27, '1,250.50' -> 1250.5, '366 kGS' -> 366. Anything else: None + a problem."""
    s = (text or "").strip()
    if not s:
        return None
    t = _UNIT_WORDS.sub("", s).replace("$", "").replace("€", "").replace("₹", "").replace(",", "").replace(" ", "")
    if _NUM.fullmatch(t):
        try:
            return Decimal(t)
        except InvalidOperation:
            pass
    problems.append(f'{label} "{s}" is not a number')
    return None


_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}


def month_end(label: str) -> date | None:
    """'Apr-25' / 'Oct-2025' -> last day of that month."""
    m = re.fullmatch(r"\s*([A-Za-z]{3})[A-Za-z]*[-\s/]*(\d{2}|\d{4})\s*", label or "")
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    y = int(m.group(2)) + (2000 if len(m.group(2)) == 2 else 0)
    mo = _MONTHS[m.group(1).lower()]
    return date(y, mo, calendar.monthrange(y, mo)[1])


def clean_date(text: str, label: str, problems: list[str], month_label: str | None = None) -> date | None:
    """Day first, as written in India: 04-03-2025, 10/02/2025, 10/02/25. Checked against the Month column."""
    s = (text or "").strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})", s) or None
    iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:[ T].*)?", s)
    try:
        if iso:
            d = date(int(iso[1]), int(iso[2]), int(iso[3]))
        elif m:
            y = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
            d = date(y, int(m[2]), int(m[1]))
        else:
            raise ValueError
    except ValueError:
        problems.append(f'{label} "{s}" is not a date')
        return None
    end = month_end(month_label) if month_label else None
    if end and d > end:
        problems.append(f'{label} {d.isoformat()} is after its month "{month_label}": check the date')
    return d


def clean_text(text: str) -> str | None:
    s = " ".join((text or "").split())
    return s or None


# ---------- linking to products ----------
class ProductIndex:
    def __init__(self, conn):
        rows = conn.execute("""SELECT id, sku, part_number, part_number_norm, coalesce(extra->>'MAKE', '') AS make
                               FROM products WHERE is_active AND sku IS NOT NULL AND sku <> ''""").fetchall()
        self.by_sku = {r["sku"].upper(): r for r in rows}
        self.by_norm: dict[str, list[dict]] = defaultdict(list)
        self.by_base: dict[str, list[dict]] = defaultdict(list)   # the number before the make suffix: 8E5600.KTSU -> 8E5600
        for r in rows:
            if r["part_number_norm"]:
                self.by_norm[r["part_number_norm"]].append(r)
            base = normalize_part_number((r["part_number"] or "").split(".")[0])
            if base:
                self.by_base[base].append(r)
        self.prefixes = get_settings().part_number_prefixes

    @staticmethod
    def is_sample(p: dict) -> bool:
        return "SAMPLE" in f"{p['part_number'] or ''} {p['make'] or ''}".upper()

    def link(self, sku_written: str | None, part: str | None) -> tuple[dict | None, str | None, str | None]:
        """(product, link, note)."""
        if sku_written:
            p = self.by_sku.get(sku_written.strip().upper())
            if p:
                return p, "sku", None
            return None, None, f"SKU {sku_written} is not in the item list"
        norm = normalize_part_number(part) or ""
        if not norm:
            return None, None, "no SKU and no part number"
        variants = prefix_variants(norm, self.prefixes)
        found = {r["id"]: r for v in variants for r in self.by_norm.get(v, [])}
        if not found:
            # The full number before the make suffix (the user's rule: 7Y1434 = 7Y1434.ITR, 8E5600 = 8E5600.KTSU)
            found = {r["id"]: r for v in variants for r in self.by_base.get(v, [])}
        cands = list(found.values())
        real = [r for r in cands if not self.is_sample(r)]
        if len(cands) == 1 and real:
            p = real[0]
            how = "" if normalize_part_number(p["part_number"]) in variants else f" (= {p['part_number']})"
            return p, "part number", f"linked by part number {part}{how}"
        if not cands:
            return None, None, "part number not in the item list"
        if not real:
            return None, None, "only a SAMPLE has this part number"
        return None, None, f"{len(cands)} products have this part number: choose one"


# ---------- parsing a whole sheet ----------
@dataclass
class Parsed:
    rows: list[dict] = field(default_factory=list)
    missing_headers: list[str] = field(default_factory=list)


def parse(src: Source, text: str, index: ProductIndex) -> Parsed:
    table = list(csv.reader(io.StringIO(text)))
    out = Parsed()
    if not table:
        return out
    header = [h.strip() for h in table[0]]
    pos = {h.lower(): i for i, h in enumerate(header) if h}
    out.missing_headers = [h for h in src.columns.values() if h.lower() not in pos]
    names = [h or f"col {_col_name(i)}" for i, h in enumerate(header)]

    for line_no, cells in enumerate(table[1:], start=2):
        if not any(c.strip() for c in cells):
            continue
        get = lambda f: cells[pos[src.columns[f].lower()]] if f in src.columns and src.columns[f].lower() in pos \
            and pos[src.columns[f].lower()] < len(cells) else ""
        raw = {(names[i] if i < len(names) else f"col {_col_name(i)}"): c for i, c in enumerate(cells) if c.strip()}
        problems: list[str] = []
        month = clean_text(get("month"))
        row = {
            "source": src.name, "source_row": line_no, "raw": raw,
            "sku_written": clean_text(get("sku")), "month_label": month,
            "invoice_date": clean_date(get("invoice_date"), "Invoice Date", problems, month),
            "received_date": clean_date(get("received_date"), "Date", problems),
            "invoice_no": clean_text(get("invoice_no")), "supplier": clean_text(get("supplier")),
            "description": clean_text(get("description")), "part_number": clean_text(get("part_number")),
            "make": clean_text(get("make")), "location": clean_text(get("location")), "boe_no": clean_text(get("boe_no")),
            "quantity": clean_number(get("quantity"), "Qty", problems),
            "currency": (clean_text(get("currency")) or "").upper() or None,
            "unit_price": clean_number(get("unit_price"), "Unit Price", problems),
            "weight_kg": clean_number(get("weight"), "Weight", problems),
            "factor": clean_number(get("factor"), "Factor", problems),
            "inr_unit": clean_number(get("inr_unit"), "INR", problems),
        }
        product, link, note = index.link(row["sku_written"], row["part_number"])
        row.update(product_id=product["id"] if product else None, sku=product["sku"] if product else None,
                   link=link, link_note=note, problems=problems)
        out.rows.append(row)
    return out


# ---------- report and save ----------
def report(src: Source, parsed: Parsed) -> str:
    rows = parsed.rows
    lines = [f"{src.name}: {len(rows)} rows"]
    if parsed.missing_headers:
        lines.append(f"  ! columns not found in the sheet: {parsed.missing_headers}")
    links = Counter(r["link"] or "not linked" for r in rows)
    lines.append("  linked: " + ", ".join(f"{k} {v}" for k, v in links.most_common()))
    notes = Counter(re.sub(r"^SKU \S+", "SKU …", r["link_note"]) for r in rows if not r["link"] and r["link_note"])
    for k, v in notes.most_common():
        lines.append(f"    not linked, {k}: {v}")
    probs = [(r["source_row"], p) for r in rows for p in r["problems"]]
    kinds = Counter(re.sub(r'"[^"]*"|\d{4}-\d{2}-\d{2}', "…", p) for _, p in probs)
    lines.append(f"  values that could not be read cleanly: {len(probs)}")
    for k, v in kinds.most_common():
        examples = [f"row {n}: {p}" for n, p in probs if re.sub(r'"[^"]*"|\d{4}-\d{2}-\d{2}', "…", p) == k][:3]
        lines.append(f"    {v} x {k}   e.g. {' | '.join(examples)}")
    dates = sorted(r["invoice_date"] for r in rows if r["invoice_date"])
    if dates:
        lines.append(f"  invoice dates: {dates[0]} to {dates[-1]}")
    lines.append(f"  invoices: {len({(r['supplier'], r['invoice_no']) for r in rows})}, "
                 f"suppliers: {len({r['supplier'] for r in rows if r['supplier']})}")
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for r in rows:
        if r["quantity"] is not None and r["unit_price"] is not None:
            totals[r["currency"] or "?"] += r["quantity"] * r["unit_price"]
    lines.append("  value (qty x unit price): " + ", ".join(f"{k} {v:,.2f}" for k, v in sorted(totals.items())))
    lines.append(f"  rows with weight: {sum(1 for r in rows if r['weight_kg'] is not None)}, "
                 f"with INR landed cost: {sum(1 for r in rows if r['inr_unit'] is not None)}")
    return "\n".join(lines)


COLUMNS = ["source", "source_row", "raw", "sku_written", "product_id", "sku", "link", "link_note", "month_label",
           "invoice_date", "invoice_no", "supplier", "description", "part_number", "make", "quantity", "currency",
           "unit_price", "weight_kg", "factor", "inr_unit", "received_date", "location", "boe_no", "problems"]


def save(conn, src: Source, parsed: Parsed) -> int:
    """Replace this source's rows in one transaction (all or nothing)."""
    with conn.transaction():
        conn.execute("DELETE FROM import_history WHERE source = %s", (src.name,))
        with conn.cursor() as cur:
            cur.executemany(
                f"INSERT INTO import_history ({', '.join(COLUMNS)}) VALUES ({', '.join('%s' for _ in COLUMNS)})",
                [[Jsonb(r[c]) if c == "raw" else r[c] for c in COLUMNS] for r in parsed.rows])
    return len(parsed.rows)


def keep_copy(src: Source, text: str) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = BACKUP_DIR / f"{src.name.replace(' ', '_')}-{datetime.now():%Y%m%d-%H%M%S}.csv"
    path.write_text(text, encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", choices=sorted(SOURCES))
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--save", action="store_true")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    from app.db import connect

    src = SOURCES[args.source]
    text = fetch_csv(src)
    with connect() as conn:
        parsed = parse(src, text, ProductIndex(conn))
        print(report(src, parsed))
        if parsed.missing_headers:
            print("Not saved: the sheet's columns are not as expected.")
            return 2
        if args.save:
            if src.frozen:
                print(f"frozen copy: {keep_copy(src, text)}")
            print(f"saved {save(conn, src, parsed)} rows to import_history")
        else:
            print("dry run: nothing saved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
