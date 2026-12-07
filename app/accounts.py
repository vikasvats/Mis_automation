"""Accounts page: what the accountant still has to enter in Tally, and the "entered in Tally" mark.

* Sales: one line per DISPATCH = the Out rows of In/Out (Manual)1 for one client, one PO (column J) and one date -
  sent from the Picklist here or typed in the sheet. The order number is found from the PO in Order_Log.
  Internal entries (stock correction, transfers, old stock ...) are left out.
* Purchases: one line per local purchase = the In rows for one supplier, one invoice and one date (the Local
  Purchase list's own grouping: returns / old stock / transfers left out).
Only dispatches and purchases dated from ACCOUNTS_START_DATE are listed (older ones are in Tally already).
The mark is saved here only (tally_entries); the Google Sheets are never changed.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from app.config import get_settings
from app.dashboard import DashboardError, _n, not_a_supplier, party_key
from app.local_purchase import purchases

KINDS = ("sale", "purchase")


def start_date(today: date | None = None) -> date:
    raw = get_settings().accounts_start_date
    if raw:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            raise DashboardError(f"ACCOUNTS_START_DATE in .env must be a date like 2026-11-26 (got {raw!r}).") from None
    return (today or date.today()) - timedelta(days=30)


def _key(*parts: Any) -> str:
    return "|".join(re.sub(r"\s+", " ", str(p or "")).strip().upper() for p in parts)


def _sales(conn, since: date) -> list[dict[str, Any]]:
    po2order: dict[str, str] = {}
    for r in conn.execute("""SELECT order_number, po_number FROM order_log_lines WHERE po_number <> ''
                             ORDER BY sheet_row DESC""").fetchall():
        po2order.setdefault(re.sub(r"\W", "", r["po_number"]).upper(), r["order_number"])   # the newest order
    rows = conn.execute("""
        SELECT m.sheet_row, m.move_date, m.party, m.ref, m.invoice_no, m.sku, m.qty, m.unit_price,
               coalesce(nullif(m.part_number, ''), p.part_number, '') AS part_number,
               coalesce(nullif(m.description, ''), p.description, '') AS description
        FROM stock_moves m
        LEFT JOIN LATERAL (SELECT part_number, description FROM products WHERE upper(sku) = m.sku
                           ORDER BY is_active DESC, id DESC LIMIT 1) p ON true
        WHERE m.source = 'manual' AND m.direction = 'Out' AND m.qty > 0 AND m.move_date >= %s AND m.party <> ''
        ORDER BY m.move_date DESC, m.sheet_row""", (since,)).fetchall()
    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not_a_supplier(r["party"], r["ref"], returns_too=True):
            continue   # stock correction, transfers, kit rows (BOM) ... are not sales
        ref = (r["ref"] or "").strip()
        inv = (r["invoice_no"] or "").strip()
        # one line per INVOICE: the same client + PO + day can have two of our invoices = two Tally entries
        k = _key(r["move_date"].isoformat(), party_key(r["party"]), re.sub(r"\W", "", ref), re.sub(r"\W", "", inv))
        g = groups.get(k)
        if g is None:
            g = groups[k] = {"key": k, "date": r["move_date"].isoformat(), "party": r["party"].strip(), "po": ref,
                             "order_number": po2order.get(re.sub(r"\W", "", ref).upper(), ""), "invoice": inv,
                             "items": [], "value": Decimal(0), "no_price": False}
        g["no_price"] = g["no_price"] or not r["unit_price"]
        g["value"] += (r["qty"] or 0) * (r["unit_price"] or 0)
        g["items"].append({"row": r["sheet_row"], "sku": r["sku"], "part_number": r["part_number"],
                           "description": r["description"], "qty": _n(r["qty"]), "unit_price": _n(r["unit_price"])})
    out = []
    for g in groups.values():
        rws = [i["row"] for i in g["items"]]
        g["rows"] = f"{min(rws)}–{max(rws)}" if len(rws) > 1 else str(rws[0])
        g["value"] = _n(g["value"])
        out.append(g)
    return out


def _purchases(conn, since: date, today: date) -> list[dict[str, Any]]:
    out = []
    for g in purchases(conn, "", (today - since).days + 1, limit=1_000_000):
        if not g["date"] or g["date"] < since.isoformat():
            continue
        out.append({"key": _key(g["date"], party_key(g["party"]), g["invoice"]), "date": g["date"], "party": g["party"],
                    "invoice": g["invoice"], "need_invoice": g["need_invoice"], "no_price": g["no_price"],
                    "value": g["value"], "rows": g["rows"],
                    "items": [{"row": i["row"], "sku": i["sku"], "part_number": i["part_number"], "description": i["description"],
                               "qty": i["qty"], "unit_price": i["unit_price"]} for i in g["items"]]})
    return out


def _signature(items: list[dict[str, Any]]) -> str:
    """What was entered: SKU x qty @ rate of every item, in a fixed order (row numbers move when rows are deleted)."""
    return ";".join(sorted(f"{str(i['sku']).upper()}x{i['qty']}@{i['unit_price']}" for i in items))


def _done(g: dict[str, Any]) -> bool:
    return bool(g["tally"]) and not g["tally"]["changed"]


def entries(conn, kind: str, status: str = "todo", q: str = "", today: date | None = None) -> dict[str, Any]:
    """{"rows": [...newest first], "counts": {"todo", "done"}, "start": date}. status: todo / done / all.
    A line marked as entered whose items changed since ("changed after entry") counts as to do again."""
    if kind not in KINDS:
        raise DashboardError("kind must be sale or purchase.")
    today = today or date.today()
    since = start_date(today)
    rows = _sales(conn, since) if kind == "sale" else _purchases(conn, since, today)
    marks = conn.execute("""SELECT entry_key, voucher, entered_by, entered_at, signature, items, entry_date, party_key
                            FROM tally_entries WHERE kind = %s""", (kind,)).fetchall()
    conn.commit()
    by_key = {m["entry_key"]: m for m in marks}
    # A line whose key changed since (e.g. our invoice no. typed in column L afterwards) is found by date + party +
    # items - only among marks whose own line is gone (two invoices with the same items stay apart), each used once.
    current = {g["key"] for g in rows}
    orphans: dict[tuple, list] = defaultdict(list)
    for m in marks:
        if m["entry_key"] not in current and m["signature"] and m["entry_date"]:
            orphans[(m["entry_date"].isoformat(), m["party_key"], m["signature"])].append(m)
    for g in rows:
        g["signature"] = _signature(g["items"])
    for g in rows:
        m = by_key.get(g["key"])
        if m is None:
            found = orphans.get((g["date"], party_key(g["party"]), g["signature"]))
            m = found.pop(0) if found else None
        g["tally"] = {"voucher": m["voucher"], "by": m["entered_by"], "at": m["entered_at"].isoformat(),
                      "changed": bool(m["signature"]) and m["signature"] != g["signature"],
                      "items_then": m["items"]} if m else None
    counts = {"todo": sum(1 for g in rows if not _done(g)), "done": sum(1 for g in rows if _done(g))}
    words = [w for w in q.upper().split() if w]
    shown = []
    for g in rows:
        if (status == "todo" and _done(g)) or (status == "done" and not _done(g)):
            continue
        hay = " ".join([g["party"], g.get("po", ""), g.get("order_number", ""), g["invoice"],
                        (g["tally"] or {}).get("voucher", "")] + [f"{i['sku']} {i['part_number']}" for i in g["items"]]).upper()
        if words and not all(w in hay for w in words):
            continue
        shown.append(g)
    shown.sort(key=lambda g: (g["date"], g["rows"]), reverse=True)
    return {"rows": shown, "counts": counts, "start": since.isoformat()}


def mark(conn, kind: str, key: str, voucher: str, by: str, today: date | None = None) -> dict[str, Any]:
    """Entered in Tally. Only for a dispatch / purchase that is on the list now (checked against the sheet copy)."""
    if kind not in KINDS:
        raise DashboardError("kind must be sale or purchase.")
    rows = entries(conn, kind, "all", "", today)["rows"]
    found = next((g for g in rows if g["key"] == key), None)
    if not found:
        raise DashboardError("This entry is not on the list any more (changed in the sheet?). Reload the page.")
    voucher = " ".join((voucher or "").split())[:60]
    if not voucher and found["tally"]:
        voucher = found["tally"]["voucher"]     # marked again after a change: keep the voucher no. typed before
    # the mark is kept under the line's current key: an older mark of this line found by its items (its own key is
    # gone) is moved to it. Marks of lines that still exist are never touched.
    conn.execute("""DELETE FROM tally_entries WHERE kind = %s AND entry_date = %s AND party_key = %s AND signature = %s
                    AND NOT (entry_key = ANY(%s))""",
                 (kind, found["date"], party_key(found["party"]), found["signature"], [g["key"] for g in rows]))
    conn.execute("""INSERT INTO tally_entries (kind, entry_key, voucher, entered_by, party, value, signature, items, entry_date, party_key)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (kind, entry_key) DO UPDATE SET voucher = EXCLUDED.voucher, entered_by = EXCLUDED.entered_by,
                        entered_at = now(), value = EXCLUDED.value, signature = EXCLUDED.signature, items = EXCLUDED.items,
                        entry_date = EXCLUDED.entry_date, party_key = EXCLUDED.party_key""",
                 (kind, key, voucher, by, found["party"], found["value"], found["signature"], len(found["items"]),
                  found["date"], party_key(found["party"])))
    conn.commit()
    return {"ok": True}


def undo(conn, kind: str, key: str, today: date | None = None) -> dict[str, Any]:
    """Back to "to enter": the line's mark, also one found by its items (key changed since)."""
    if kind not in KINDS:
        raise DashboardError("kind must be sale or purchase.")
    n = conn.execute("DELETE FROM tally_entries WHERE kind = %s AND entry_key = %s", (kind, key)).rowcount
    if not n:
        rows = entries(conn, kind, "all", "", today)["rows"]
        g = next((x for x in rows if x["key"] == key), None)
        if g and g["tally"]:   # its mark was found by its items: remove that one (a mark whose own line is gone)
            n = conn.execute("""DELETE FROM tally_entries WHERE ctid = (SELECT ctid FROM tally_entries WHERE kind = %s
                                AND entry_date = %s AND party_key = %s AND signature = %s AND NOT (entry_key = ANY(%s)) LIMIT 1)""",
                             (kind, g["date"], party_key(g["party"]), g["signature"], [x["key"] for x in rows])).rowcount
    conn.commit()
    return {"undone": n}
