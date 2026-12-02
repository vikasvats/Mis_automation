"""What changed in the Google Sheets between two reads (the Sheets page's "Changes" tab, 2026-12-02).

Every read of Order_Log / In/Out (Manual)1 / IMPORT IN replaces the platform's copy. Just before that, the old copy
and the new rows are compared by their CONTENTS, so rows that only moved up or down (a row deleted above them, the
sheet sorted) are not changes. What is left: rows only in the old copy and rows only in the new one. Two of those are
one CHANGED row when they are at the same row number with the same SKU, or (else) have the same order + SKU / SKU +
date; the rest were REMOVED or ADDED. Nothing in the sheets is ever touched.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from psycopg.types.json import Jsonb

KEEP_DAYS = 90
MAX_LOGGED = 2000          # one read with more differences than this: the first ones are listed, plus a note

# per copy: the sheet's name, the compared fields (labels), how two versions of one row are recognised
# In/Out and IMPORT IN: Part No / Description / Make are looked up from the item list by the SKU (99% the same as the
# item list): they are shown, not compared, so editing one item in the item list doesn't "change" all its rows.
MOVE_CMP = (("sku", "SKU"), ("direction", "In/Out"), ("date_text", "Date"), ("qty_text", "Qty"), ("ref", "Ref (J)"),
            ("party", "Party (K)"), ("invoice_no", "Invoice (L)"), ("unit_price", "Price"), ("location", "Location"))
MOVE_SHOW = MOVE_CMP[:4] + (("part_number", "Part No"), ("description", "Description")) + MOVE_CMP[4:]
OL_CMP = (("order_number", "Order No"), ("order_date", "Date"), ("customer", "Client"), ("po_number", "PO No"), ("sku", "SKU"),
          ("part_number", "Part No"), ("description", "Description"), ("make", "Make"), ("ordered_qty", "Qty"),
          ("unit_price", "Rate"), ("enquiry_number", "Enquiry"), ("status", "Status"))


def _v(x: Any) -> str:
    if x is None:
        return ""
    if isinstance(x, Decimal):
        x = x.normalize()
        return format(x, "f")
    if hasattr(x, "isoformat"):
        return x.isoformat()
    return str(x).strip()


SCALE = {"unit_price": Decimal("0.01"), "qty": Decimal("0.001"), "ordered_qty": Decimal("0.001")}   # as the copy stores them


def _fv(r: dict, f: str) -> str:
    x = r.get(f)
    if f in SCALE and isinstance(x, (Decimal, int, float)) and not isinstance(x, bool):
        try:
            x = Decimal(str(x)).quantize(SCALE[f], rounding=ROUND_HALF_UP)   # as Postgres rounds
        except Exception:  # noqa: BLE001  (too big: compared as it is)
            pass
    return _v(x)


def _content(r: dict, cmp: tuple) -> tuple:
    return tuple(_fv(r, f) for f, _ in cmp)


def diff(old: list[dict], new: list[dict], cmp: tuple, key) -> list[dict[str, Any]]:
    """[{kind, old, new, fields: [(label, old, new)]}] between two copies of one tab."""
    oc, nc = Counter(_content(r, cmp) for r in old), Counter(_content(r, cmp) for r in new)
    gone, came = oc - nc, nc - oc
    if not gone and not came:
        return []

    def pick(rows, left):
        out = []
        for r in rows:
            c = _content(r, cmp)
            if left[c] > 0:
                left[c] -= 1
                out.append(r)
        return out
    olds, news = pick(old, Counter(gone)), pick(new, Counter(came))
    pairs, used_o, used_n = [], set(), set()
    by_row = {(r.get("sheet_row"), _v(r.get("sku"))): i for i, r in enumerate(news)}
    for i, r in enumerate(olds):                       # edited in place: same row, same SKU
        j = by_row.get((r.get("sheet_row"), _v(r.get("sku"))))
        if j is not None and j not in used_n:
            pairs.append((r, news[j])); used_o.add(i); used_n.add(j)
    by_key = defaultdict(list)
    for j, r in enumerate(news):
        if j not in used_n:
            by_key[key(r)].append(j)
    for i, r in enumerate(olds):                       # moved and edited: same order + SKU / SKU + date
        if i in used_o:
            continue
        js = by_key.get(key(r))
        if js:
            j = js.pop(0)
            pairs.append((r, news[j])); used_o.add(i); used_n.add(j)
    out = []
    for o, n in pairs:
        fields = [(lbl, _fv(o, f), _fv(n, f)) for f, lbl in cmp if _fv(o, f) != _fv(n, f)]
        out.append({"kind": "changed", "old": o, "new": n, "fields": fields})
    out += [{"kind": "removed", "old": r, "new": None, "fields": []} for i, r in enumerate(olds) if i not in used_o]
    out += [{"kind": "added", "old": None, "new": r, "fields": []} for j, r in enumerate(news) if j not in used_n]
    return out


def _row_text(r: dict, cmp: tuple) -> str:
    return " · ".join(f"{lbl} {_fv(r, f)}" for f, lbl in cmp if _fv(r, f))


def _json(r: dict | None) -> Jsonb | None:
    return Jsonb({k: _v(v) for k, v in r.items()}) if r else None


def record(conn, tab: str, old: list[dict], new: list[dict]) -> int:
    """Compare and write the differences (call before the copy is replaced). A first copy (old empty) is not compared."""
    if not old:
        return 0
    if tab == "Order_Log":
        cmp, show, key = OL_CMP, OL_CMP, (lambda r: (_v(r.get("order_number")), _v(r.get("sku"))))
    else:
        cmp, show, key = MOVE_CMP, MOVE_SHOW, (lambda r: (_v(r.get("sku")), _v(r.get("direction")), _v(r.get("date_text"))))
    found = diff(old, new, cmp, key)
    if not found:
        return 0
    platform_orders: set[str] = set()
    edited_rows: set[int] = set()
    if tab == "Order_Log":
        platform_orders = {r["order_number"] for r in conn.execute(
            "SELECT order_number FROM orders WHERE status = 'sent' AND order_number IS NOT NULL AND sent_at > now() - interval '1 day'").fetchall()}
    edited_rows = {r["sheet_row"] for r in conn.execute(
        "SELECT sheet_row FROM sheet_edits WHERE tab = %s AND status = 'written' AND at > now() - interval '1 day'", (tab,)).fetchall()}
    rows = []
    for d in found[:MAX_LOGGED]:
        r = d["new"] or d["old"]
        via = ""
        if d["kind"] == "added" and _v(r.get("order_number")) in platform_orders:
            via = "platform"
        if d["kind"] == "changed" and r.get("sheet_row") in edited_rows:
            via = "platform"
        summary = "; ".join(f"{lbl}: {a or '(blank)'} → {b or '(blank)'}" for lbl, a, b in d["fields"]) if d["kind"] == "changed" \
            else _row_text(r, show)
        rows.append((tab, d["kind"], r.get("sheet_row"), _v(r.get("order_number") or r.get("party") or r.get("ref"))[:200],
                     _v(r.get("sku"))[:60], summary[:2000], via, _json(d["old"]), _json(d["new"])))
    if len(found) > MAX_LOGGED:
        rows.append((tab, "changed", None, "", "", f"… and {len(found) - MAX_LOGGED} more differences in this read (not listed one by one)",
                     "", None, None))
    with conn.cursor() as cur:
        cur.executemany("""INSERT INTO sheet_changes (tab, kind, sheet_row, ref, sku, summary, via, old_row, new_row)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""", rows)
    conn.execute(f"DELETE FROM sheet_changes WHERE at < now() - interval '{KEEP_DAYS} days'")
    return len(found)
