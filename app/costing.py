"""Costing (Quotation page, the user's request of 2026-12-08): what was paid for each item, every year.

Every purchase the platform knows, newest first per item:
  * imports (import_history): the old import register (FY23-24, FY24-25, FY25-26 up to October 2025), the FY 2025-26
    IMS file's IMPORT IN (Nov 2025 - Mar 2026) and the current IMPORT IN (refreshed with the stock).
    Price in the supplier's money (IMPORT IN column N), the money (O) and the landed rupee rate (P = N x FACTOR).
  * local purchases (In rows of In/Out (Manual)1 with a unit price, from a real supplier): the current year
    (stock_moves) and the FY 2025-26 IMS file's (past_stock_moves, read once: python -m app.costing load-fy2526 --save).

An item is its SKU. A row without one (the old register wrote no SKUs) is linked by part number when exactly one item
has it (import_history's rule); otherwise it stays listed under its part number ("no SKU"), never guessed.
The latest rate is the newest purchase, whatever the year; the history shows all of them. Read only.
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import threading
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import requests

from app.dashboard import _n, not_a_supplier, parse_moves
from app.import_history import ProductIndex, month_end
from app.utils import normalize_part_number

SOURCE_TEXT = {
    "FY2023-24 register": "Import register FY23-24", "FY2024-25 register": "Import register FY24-25",
    "FY2025-26 register": "Import register FY25-26", "FY2025-26 IMPORT IN": "IMPORT IN (FY 2025-26 file)",
    "IMPORT IN": "IMPORT IN", "FY2025-26 In/Out (Manual)1": "In/Out (FY 2025-26 file)", "manual": "In/Out (Manual)1",
}
PAST = {   # closed years' In/Out (Manual)1, read once
    "fy2526": ("FY2025-26 In/Out (Manual)1", "1oXHTrk9R9EqK0zc9MT8innZVsGp7LKEcI1gR1DmwZV4", "1525898616"),
}
BACKUP_DIR = Path(__file__).resolve().parents[2] / "Ims_automations_backups" / "history"
PAST_FIELDS = ("source", "sheet_row", "sku", "direction", "move_date", "date_text", "qty", "qty_text", "part_number",
               "description", "make", "ref", "party", "invoice_no", "unit_price", "location")


def fy_of(d: date | None) -> str:
    if not d:
        return ""
    y = d.year if d.month >= 4 else d.year - 1
    return f"FY {y}-{(y + 1) % 100:02d}"


def _norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _sku_order(sku: str) -> tuple:
    m = re.fullmatch(r"([A-Z]*)(\d+)(.*)", sku or "")
    return (m[1], int(m[2]), m[3]) if m else (sku or "", 0, "")


# ------------------------------------------------------------------------------------------- the purchases
def _purchases(conn) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    # a 0 is no figure: the sheet shows INR 0 when the FACTOR was never filled in
    for r in conn.execute("""SELECT source, source_row, upper(sku) AS sku, sku_written, link_note, month_label,
                                    invoice_date, received_date, invoice_no, supplier, description, part_number, make,
                                    quantity, currency, nullif(unit_price, 0) AS unit_price, nullif(factor, 0) AS factor,
                                    nullif(inr_unit, 0) AS inr_unit, weight_kg
                             FROM import_history WHERE unit_price > 0 OR inr_unit > 0""").fetchall():
        d, note, end = r["invoice_date"], None, month_end(r["month_label"]) if r["month_label"] else None
        if d is None:
            d = r["received_date"] or end
            if d and d == end:
                note = f'no clear invoice date: placed by its month ("{r["month_label"]}")'
        elif end and d > end:   # a typing slip in the year (12/12/2024 in the month "Jan-24")
            note, d = f'invoice date written {r["invoice_date"]:%d/%m/%Y}, after its month "{r["month_label"]}": placed by the month', end
        # a SKU written in the sheet but not in the item list stays that SKU (never moved to another by part number)
        out.append({"kind": "import", "source": r["source"], "row": r["source_row"],
                    "sku": r["sku"] or (r["sku_written"] or "").strip().upper(),
                    "part_number": r["part_number"] or "", "description": r["description"] or "", "make": r["make"] or "",
                    "supplier": r["supplier"] or "", "invoice_no": r["invoice_no"] or "", "date": d,
                    "received": r["received_date"], "qty": r["quantity"], "currency": r["currency"] or "",
                    "price": r["unit_price"], "factor": r["factor"], "inr": r["inr_unit"], "weight": r["weight_kg"],
                    "note": note, "link_note": None if r["sku"] else r["link_note"]})
    for table, label in (("past_stock_moves", None), ("stock_moves", "manual")):
        where = "direction = 'In' AND unit_price > 0" + (" AND source = 'manual'" if table == "stock_moves" else "")
        for r in conn.execute(f"""SELECT source, sheet_row, upper(sku) AS sku, move_date, qty, part_number, description,
                                         make, ref, party, invoice_no, unit_price FROM {table} WHERE {where}""").fetchall():
            if not r["party"] or not_a_supplier(r["party"], r["ref"]):   # stock correction, kits, returns ...: not bought
                continue
            out.append({"kind": "local", "source": label or r["source"], "row": r["sheet_row"], "sku": r["sku"] or "",
                        "part_number": r["part_number"] or "", "description": r["description"] or "",
                        "make": r["make"] or "", "supplier": r["party"], "invoice_no": r["invoice_no"] or r["ref"] or "",
                        "date": r["move_date"], "received": r["move_date"], "qty": r["qty"], "currency": "INR",
                        "price": r["unit_price"], "factor": None, "inr": r["unit_price"], "weight": None, "note": None,
                        "link_note": None})
    conn.commit()
    return out


def _p_out(p: dict[str, Any]) -> dict[str, Any]:
    f = lambda v: None if v is None else _n(Decimal(str(v)))  # noqa: E731
    return {"kind": p["kind"], "source": SOURCE_TEXT.get(p["source"], p["source"]), "row": p["row"], "fy": fy_of(p["date"]),
            "date": p["date"].isoformat() if p["date"] else None,
            "received": p["received"].isoformat() if p["received"] else None,
            "supplier": p["supplier"], "invoice_no": p["invoice_no"], "qty": f(p["qty"]), "currency": p["currency"],
            "price": f(p["price"]), "factor": f(p["factor"]), "inr": f(p["inr"]), "weight": f(p["weight"]),
            "part_number": p["part_number"], "description": p["description"], "note": p["note"], "link_note": p["link_note"]}


# ------------------------------------------------------------------------------------------- items (cached)
_cache: dict[str, Any] = {"sig": None, "items": None}
_lock = threading.Lock()


def _signature(conn) -> tuple:
    r = conn.execute("""SELECT (SELECT max(loaded_at) FROM import_history) AS a, (SELECT count(*) FROM import_history) AS b,
                               (SELECT max(id) FROM stock_moves) AS c, (SELECT count(*) FROM stock_moves) AS d,
                               (SELECT max(loaded_at) FROM past_stock_moves) AS e, (SELECT count(*) FROM past_stock_moves) AS f,
                               (SELECT count(*) FROM products WHERE is_active) AS g""").fetchone()
    conn.commit()
    return tuple(r.values())


def _key(p: dict[str, Any]) -> str:
    if p["sku"]:
        return p["sku"]
    if _norm(p["part_number"]):
        return "PN:" + (normalize_part_number(p["part_number"]) or _norm(p["part_number"]))
    return "DESC:" + _norm(p["description"])[:60]


def items(conn) -> list[dict[str, Any]]:
    sig = _signature(conn)
    with _lock:
        if _cache["sig"] == sig and _cache["items"] is not None:
            return _cache["items"]
    groups: dict[str, list[dict[str, Any]]] = {}
    for p in _purchases(conn):
        groups.setdefault(_key(p), []).append(p)
    prod = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, coalesce(extra->>'MAKE', '') AS make
           FROM products WHERE is_active AND sku IS NOT NULL AND sku <> '' ORDER BY upper(sku), id DESC""").fetchall()}
    conn.commit()
    idx = ProductIndex(conn)   # for a "no SKU" row: the items that have its part number (shown, never chosen here)
    out = []
    for key, ps in groups.items():
        ps.sort(key=lambda p: (p["date"] or date.min, p["row"]), reverse=True)
        latest = ps[0]
        prev = next((p for p in ps[1:] if p["inr"] is not None), None)
        # the user's rule: no latest rate -> the past one (marked with its date on the page)
        rate = latest if latest["inr"] is not None else prev
        pr = prod.get(key) if latest["sku"] else None
        part = (pr and pr["part_number"]) or next((p["part_number"] for p in ps if p["part_number"]), "")
        desc = (pr and pr["description"]) or next((p["description"] for p in ps if p["description"]), "")
        make = (pr and pr["make"]) or next((p["make"] for p in ps if p["make"]), "")
        change = None
        if latest["inr"] is not None and prev is not None and prev["inr"]:
            change = round(float((Decimal(str(latest["inr"])) - Decimal(str(prev["inr"]))) / Decimal(str(prev["inr"])) * 100), 1)
        same = []
        if not latest["sku"] and key.startswith("PN:"):
            n = key[3:]
            same = sorted({r["sku"].upper() for r in idx.by_norm.get(n, []) or idx.by_base.get(n, [])}, key=_sku_order)[:8]
        words = " ".join([key, part, desc, make] + [f'{p["part_number"]} {p["description"]} {p["supplier"]}' for p in ps])
        out.append({"key": key, "sku": latest["sku"], "part_number": part, "description": desc, "make": make,
                    "no_sku": not latest["sku"], "in_item_list": bool(pr),
                    "link_note": next((p["link_note"] for p in ps if p["link_note"]), None) if not latest["sku"] else None,
                    "same_part_skus": same,
                    "n": len(ps), "kinds": sorted({p["kind"] for p in ps}),
                    "latest": _p_out(latest), "prev_inr": None if prev is None else _n(Decimal(str(prev["inr"]))),
                    "prev_date": prev["date"].isoformat() if prev and prev["date"] else None, "change_pct": change,
                    "rate_inr": None if rate is None else _n(Decimal(str(rate["inr"]))),
                    "rate_from_before": rate is not None and rate is not latest,
                    "rate_date": rate["date"].isoformat() if rate is not None and rate["date"] else None,
                    "_hay": words.lower(), "_norm": _norm(words), "_ps": ps})
    with _lock:
        _cache.update(sig=sig, items=out)
    return out


def search(conn, q: str = "", sort: str = "latest", kind: str = "", offset: int = 0, limit: int = 100) -> dict[str, Any]:
    """All items with a purchase (or those matching q: every word in the SKU, part no., description, make or
    supplier; a part number is also matched without its dashes, dots and spaces), newest purchase first."""
    rows = items(conn)
    for word in (q or "").lower().split():
        w = _norm(word)
        rows = [r for r in rows if word in r["_hay"] or (len(w) >= 3 and w in r["_norm"])]
    if kind in ("import", "local"):
        rows = [r for r in rows if r["latest"]["kind"] == kind]
    if sort == "sku":
        rows = sorted(rows, key=lambda r: (r["no_sku"], _sku_order(r["sku"]), r["part_number"]))
    elif sort == "item":
        rows = sorted(rows, key=lambda r: (r["description"].upper(), r["part_number"]))
    else:
        rows = sorted(rows, key=lambda r: r["latest"]["date"] or "", reverse=True)
    whole = _norm(q or "")
    if whole:   # the SKU or part number typed exactly comes first (AE904 before AE9040, AE9041 ...)
        exact = lambda r: whole == _norm(r["sku"]) or whole == _norm(r["part_number"]) or \
            any(whole == _norm(p["part_number"]) for p in r["_ps"])  # noqa: E731
        rows = sorted(rows, key=lambda r: not exact(r))
    offset, limit = max(0, offset), max(1, min(limit, 500))
    return {"total": len(rows), "offset": offset,
            "items": [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows[offset:offset + limit]]}


def history(conn, key: str) -> dict[str, Any]:
    it = next((r for r in items(conn) if r["key"] == (key or "").strip()), None)
    if it is None:
        return {"item": None, "purchases": []}
    return {"item": {k: v for k, v in it.items() if not k.startswith("_")}, "purchases": [_p_out(p) for p in it["_ps"]]}


def sources(conn) -> list[dict[str, Any]]:
    """What the Costing tab is made of: each source, its rows (with a price) and its dates."""
    by: dict[tuple, list] = {}
    for it in items(conn):
        for p in it["_ps"]:
            by.setdefault((p["source"], p["kind"]), []).append(p["date"])
    out = []
    for (s, kind), ds in by.items():
        dd = [d for d in ds if d]
        out.append({"source": SOURCE_TEXT.get(s, s), "kind": kind, "rows": len(ds),
                    "from": min(dd).isoformat() if dd else None, "to": max(dd).isoformat() if dd else None})
    return sorted(out, key=lambda x: x["from"] or "9999")


# ------------------------------------------------------------------------------------------- loading a closed year
def load_past(conn, key: str, save: bool) -> str:
    label, sheet_id, gid = PAST[key]
    r = requests.get(f"https://docs.google.com/spreadsheets/d/{sheet_id}/export", params={"format": "csv", "gid": gid},
                     timeout=(10, 180))
    if r.status_code != 200 or "csv" not in r.headers.get("content-type", ""):
        raise RuntimeError(f"Could not read {label} (HTTP {r.status_code}). Is the sheet shared 'anyone with the link'?")
    text = r.content.decode("utf-8")
    moves = [m | {"source": label} for m in parse_moves(list(csv.reader(io.StringIO(text))), "manual")
             if m["direction"] == "In" and m["unit_price"]]
    bought = [m for m in moves if m["party"] and not not_a_supplier(m["party"], m["ref"])]
    dates = sorted(m["move_date"] for m in bought if m["move_date"])
    rep = (f"{label}: {len(moves)} In rows with a unit price, {len(bought)} of them bought from a supplier"
           + (f" ({dates[0]} to {dates[-1]})" if dates else ""))
    if not save:
        return rep + "\ndry run: nothing saved"
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    copy = BACKUP_DIR / f"{label.replace(' ', '_').replace('/', '-')}-{datetime.now():%Y%m%d-%H%M%S}.csv"
    copy.write_text(text, encoding="utf-8")
    with conn.transaction():
        conn.execute("DELETE FROM past_stock_moves WHERE source = %s", (label,))
        with conn.cursor() as cur:
            cur.executemany(f"INSERT INTO past_stock_moves ({', '.join(PAST_FIELDS)}) VALUES ({', '.join('%s' for _ in PAST_FIELDS)})",
                            [[m[f] for f in PAST_FIELDS] for m in moves])
    conn.commit()
    return rep + f"\nfrozen copy: {copy}\nsaved {len(moves)} rows to past_stock_moves"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Costing: load a closed year's In/Out (Manual)1 (local purchases).")
    ap.add_argument("what", choices=[f"load-{k}" for k in PAST])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--save", action="store_true")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    from app.db import connect
    with connect() as conn:
        print(load_past(conn, args.what.removeprefix("load-"), args.save))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
