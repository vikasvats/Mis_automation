"""Reorder page: what to buy for stock, and how much, from real sales (Out rows of In/Out (Manual)1), the live stock,
what open customer orders still need, and what is already ordered from a supplier.

Local and imported items are kept apart. An imported item takes longer to reach the warehouse: its lead time is the
days the supplier needs to get it ready (a setting) + that supplier's usual shipping time, measured from the import
history (supplier invoice date -> received date). When an import can't arrive before the stock runs out, the page also
says how many to buy locally now (only for items that were bought locally before).

  daily use      = Out qty in the last `days` days ÷ days     (stock corrections, internal moves and returns not counted)
  reorder level  = daily use × lead time × safety factor      (lead / safety from the product sheet; local 15 days if blank)
  available      = stock − still owed to open orders + already ordered (not yet in)
  order up to    = reorder level + cover days of use          (local 30, import 60: imports are ordered less often)
  suggested qty  = order up to − available, rounded up (to the MOQ when the product sheet has one)

Listed: items short for open orders; regular sellers (sold in about half the months of the period) at or under their
reorder level; and a watch list (sold in fewer months, under the level). Read-only towards the sheets: only the
"Ordered" marks are saved, here (reorder_orders); a mark closes by itself when the In rows for it have come."""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.dashboard import NOT_PURCHASE, NOT_SUPPLIERS, _n, fy_start, not_a_supplier, party_key, pending_orders, suppliers

LOCAL_LEAD = 15             # days, when the product sheet has no lead time
UNKNOWN_SHIP = 30           # shipping days for an import supplier without history
IMPORT_AGE_DAYS = 540       # an import older than this does not make an item "imported"
MAX_QTY = Decimal(1_000_000)
SETTINGS = {"days": (180, 30, 365), "cover_local": (30, 1, 365), "cover_import": (60, 1, 365), "prep": (30, 0, 365)}


class ReorderError(Exception):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def settings(**given: Any) -> dict[str, int]:
    out = {}
    for k, (default, lo, hi) in SETTINGS.items():
        v = given.get(k)
        try:
            v = default if v in (None, "") else int(v)
        except (TypeError, ValueError):
            raise ReorderError(f"{k}: give a whole number of days.") from None
        if not lo <= v <= hi:
            raise ReorderError(f"{k}: between {lo} and {hi} days.")
        out[k] = v
    return out


def _pos(v: Any) -> Decimal | None:
    """A number from the product sheet ("15", "1.50"); None when blank, not a number or not more than 0."""
    try:
        d = Decimal(str(v).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return d if d > 0 else None


def _not_a_sale(party: str | None) -> bool:
    """Out rows that are not real use: stock corrections, internal moves (sets -> loose), returns, old stock."""
    return party_key(party or "") in NOT_SUPPLIERS or bool(NOT_PURCHASE.search(party or ""))


def _ceil(v: Decimal) -> int:
    return int(math.ceil(float(v))) if v > 0 else 0


# --------------------------------------------------------------------------- "Ordered" marks
def _arrivals(conn, marks: list[dict[str, Any]]) -> dict[int, Decimal]:
    """How much of each open mark has come In since it was ordered (In rows from a supplier, the oldest mark first)."""
    if not marks:
        return {}
    skus = sorted({m["sku"] for m in marks})
    since = min(_day(m) for m in marks)
    came: dict[str, list[list]] = defaultdict(list)     # sku -> [[date, qty left], ...]
    for r in conn.execute("""SELECT sku, move_date, qty, party, ref FROM stock_moves WHERE direction = 'In' AND qty > 0
                             AND sku = ANY(%s) AND move_date >= %s ORDER BY move_date, sheet_row""", (skus, since)).fetchall():
        if not not_a_supplier(r["party"], r["ref"]):
            came[r["sku"]].append([r["move_date"], r["qty"]])
    out: dict[int, Decimal] = {}
    for m in sorted(marks, key=lambda x: (x["ordered_at"], x["id"])):
        need, got = m["qty"], Decimal(0)
        for c in came.get(m["sku"], []):
            if c[1] <= 0 or c[0] < _day(m):
                continue
            take = min(c[1], need - got)
            c[1] -= take
            got += take
            if got >= need:
                break
        out[m["id"]] = got
    return out


def _day(m: dict[str, Any]) -> date:
    """The day a mark was made, in this computer's time zone (the database answers in UTC: 1 am in India is the day before)."""
    return m["ordered_at"].astimezone().date()


def _open_marks(conn) -> list[dict[str, Any]]:
    return conn.execute("SELECT * FROM reorder_orders WHERE status = 'open' ORDER BY ordered_at, id").fetchall()


def on_order_by_sku(conn, today: date | None = None) -> dict[str, dict[str, Any]]:
    """Per SKU, what was marked Ordered and has not come in yet (for the Dashboard): qty still to come, the earliest
    expected date, how many days late (0 = not late), the supplier(s)."""
    today = today or date.today()
    marks = _open_marks(conn)
    got = _arrivals(conn, marks)
    out: dict[str, dict[str, Any]] = {}
    for m in marks:
        left = m["qty"] - got.get(m["id"], Decimal(0))
        if left <= 0:
            continue
        x = out.setdefault(m["sku"], {"qty": Decimal(0), "expected": None, "late_days": 0, "suppliers": []})
        x["qty"] += left
        if m["expected_date"] and (x["expected"] is None or m["expected_date"] < x["expected"]):
            x["expected"] = m["expected_date"]
        if m["expected_date"] and m["expected_date"] < today:
            x["late_days"] = max(x["late_days"], (today - m["expected_date"]).days)
        if m["supplier"] and m["supplier"] not in x["suppliers"]:
            x["suppliers"].append(m["supplier"])
    return {k: {**v, "qty": _n(v["qty"]), "expected": v["expected"].isoformat() if v["expected"] else None}
            for k, v in out.items()}


def close_arrived(conn) -> int:
    """Marks whose full quantity came In are closed ("received"). Run after each In/Out read."""
    marks = _open_marks(conn)
    got = _arrivals(conn, marks)
    done = [m["id"] for m in marks if got.get(m["id"], 0) >= m["qty"]]
    if done:
        conn.execute("""UPDATE reorder_orders SET status = 'received', closed_how = 'came In', closed_at = now()
                        WHERE id = ANY(%s) AND status = 'open'""", (done,))
    conn.commit()
    return len(done)


def mark_ordered(conn, body: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    sku = str(body.get("sku") or "").strip().upper()
    if not sku:
        raise ReorderError("Choose an item.")
    if not conn.execute("SELECT 1 FROM products WHERE upper(sku) = %s AND is_active", (sku,)).fetchone():
        raise ReorderError(f"{sku} is not in the ITEM LIST (or not active).")
    try:
        qty = Decimal(str(body.get("qty")).strip())
    except (InvalidOperation, ValueError):
        raise ReorderError("Type the quantity ordered.") from None
    if not (0 < qty <= MAX_QTY) or qty != qty.quantize(Decimal("0.001")):
        raise ReorderError("The quantity must be more than 0 (up to 3 decimals).")
    kind = body.get("kind")
    if kind not in ("local", "import"):
        raise ReorderError("Say whether it is a local purchase or an import.")
    expected = body.get("expected_date") or None
    if expected:
        try:
            expected = date.fromisoformat(str(expected)[:10])
        except ValueError:
            raise ReorderError("The expected date is not a date.") from None
    supplier = " ".join(str(body.get("supplier") or "").split())[:200]
    note = " ".join(str(body.get("note") or "").split())[:300]
    who = (user or {}).get("username") or "(no login)"
    r = conn.execute("""INSERT INTO reorder_orders (sku, qty, kind, supplier, expected_date, note, ordered_by)
                        VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                     (sku, qty, kind, supplier, expected, note, who)).fetchone()
    conn.commit()
    return {"id": r["id"]}


def set_status(conn, mark_id: int, status: str, user: dict[str, Any] | None) -> dict[str, Any]:
    """Close a mark by hand: 'received' (it came, entered another way) or 'cancelled' (not ordered after all)."""
    if status not in ("received", "cancelled"):
        raise ReorderError("Unknown status.")
    who = (user or {}).get("username") or "(no login)"
    n = conn.execute("""UPDATE reorder_orders SET status = %s, closed_how = 'by hand', closed_by = %s, closed_at = now()
                        WHERE id = %s AND status = 'open'""", (status, who, mark_id)).rowcount
    conn.commit()
    if not n:
        raise ReorderError("This mark is not open any more (reload the page).", 409)
    return {"ok": True}


# --------------------------------------------------------------------------- the list
def build(conn, today: date | None = None, **given: Any) -> dict[str, Any]:
    s = settings(**given)
    today = today or date.today()
    days = s["days"]
    # the year's In/Out sheet starts in April: a period reaching back before the first Out row would make every item
    # look slower than it is, so only the days that have data are counted
    first = conn.execute("""SELECT min(move_date) AS d FROM stock_moves WHERE source = 'manual' AND direction = 'Out'
                            AND move_date >= %s""", (fy_start(today) - timedelta(days=366),)).fetchone()["d"]
    if first and (today - first).days + 1 < days:
        days = max((today - first).days + 1, 1)
    start = today - timedelta(days=days)
    months_in = max(round(days / 30), 1)
    regular_min = max(2, math.ceil(months_in / 2))         # 180 days: sold in 3+ of ~6 months

    sold: dict[str, dict[str, Any]] = defaultdict(lambda: {"qty": Decimal(0), "months": set()})
    for r in conn.execute("""SELECT sku, move_date, qty, party FROM stock_moves WHERE source = 'manual' AND direction = 'Out'
                             AND qty > 0 AND move_date > %s AND move_date <= %s""", (start, today)).fetchall():
        if _not_a_sale(r["party"]):
            continue
        x = sold[r["sku"]]
        x["qty"] += r["qty"]
        x["months"].add((r["move_date"].year, r["move_date"].month))

    owed: dict[str, Decimal] = defaultdict(Decimal)
    for o in pending_orders(conn, today):
        for ln in o["lines"]:
            if not ln["closed"]:
                owed[ln["sku"].upper()] += Decimal(str(ln["pending"]))

    marks = _open_marks(conn)
    got = _arrivals(conn, marks)
    on_order: dict[str, Decimal] = defaultdict(Decimal)
    for m in marks:
        on_order[m["sku"]] += max(m["qty"] - got.get(m["id"], 0), Decimal(0))

    keys = sorted(set(sold) | {k for k, v in owed.items() if v > 0})
    prod = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra FROM products
           WHERE is_active AND upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC""", (keys,)).fetchall()}
    stock = {r["sku"]: r["closing_stock"] for r in conn.execute(
        "SELECT sku, closing_stock FROM product_stock WHERE sku = ANY(%s)", (keys,)).fetchall()}

    # imports: the latest import of each SKU, and each supplier's usual shipping time (median, per invoice)
    imp: dict[str, dict[str, Any]] = {}
    for r in conn.execute("""SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, supplier, invoice_date, currency, unit_price,
                                    inr_unit FROM import_history
                             WHERE sku IS NOT NULL AND invoice_date >= %s AND upper(sku) = ANY(%s)
                             ORDER BY upper(sku), invoice_date DESC, id DESC""",
                          (today - timedelta(days=IMPORT_AGE_DAYS), keys)).fetchall():
        imp[r["sku"]] = r
    ship = {r["s"]: (int(r["med"]), r["n"]) for r in conn.execute(
        """WITH inv AS (SELECT upper(supplier) AS s, invoice_no, min(invoice_date) AS i, min(received_date) AS r
                        FROM import_history WHERE supplier IS NOT NULL AND received_date >= invoice_date
                        AND received_date - invoice_date < 365 GROUP BY 1, 2)
           SELECT s, count(*) AS n, percentile_disc(0.5) WITHIN GROUP (ORDER BY r - i) AS med FROM inv GROUP BY s""").fetchall()}
    sup = suppliers(conn, keys)
    from app import bom
    try:
        bom_parents = set(bom.parent_skus(conn))
    except Exception:  # noqa: BLE001  (no BOM uploaded yet: nothing is a kit)
        conn.rollback()
        bom_parents = set()

    rows = []
    for sku in keys:
        p = prod.get(sku)
        if p is None:                  # not in the ITEM LIST (an Order_Log typo): "Data to check" on the Dashboard
            continue
        ex = p["extra"] or {}
        so = sold.get(sku)
        qty_sold = so["qty"] if so else Decimal(0)
        months = len(so["months"]) if so else 0
        daily = qty_sold / days
        st = stock.get(sku) or Decimal(0)
        ow, oo = owed.get(sku, Decimal(0)), on_order.get(sku, Decimal(0))
        available = st - ow + oo
        local = [x for x in sup.get(sku, []) if not x["import"]]
        last_local = local[0]["last_date"] if local else None
        im = imp.get(sku)
        is_import = bool(im) and (not last_local or (im["invoice_date"] and im["invoice_date"].isoformat() >= last_local))
        safety = _pos(ex.get("Safety Factor")) or Decimal(1)
        if is_import:
            sd, sn = ship.get((im["supplier"] or "").upper(), (None, 0))
            lead = s["prep"] + (sd if sd is not None else UNKNOWN_SHIP)
            cover = s["cover_import"]
        else:
            sd, sn = None, 0
            lead = int(_pos(ex.get("Lead Time (From Indent to Receipt)")) or LOCAL_LEAD)
            cover = s["cover_local"]
        level = daily * lead * safety
        up_to = level + daily * cover
        if available < 0:
            group = "short"
        elif months >= regular_min and available <= level:
            group = "regular"
        elif months >= 2 and available <= level:
            group = "watch"
        else:
            continue
        sugg = _ceil(up_to - available)
        moq = _pos(ex.get("MOQ"))
        if moq and sugg:
            sugg = _ceil(math.ceil(sugg / moq) * moq)
        if sugg <= 0:
            continue
        now_left = st - ow                                     # what is left for new sales, without what is on order
        runout = None if daily <= 0 else max(int(max(now_left, 0) / daily), 0)
        bridge = 0
        if is_import and local and (now_left <= 0 or (runout is not None and runout < lead)) and oo <= 0:
            bridge = min(_ceil(max(-now_left, Decimal(0)) + daily * (lead - (runout or 0))), sugg)
        rows.append({
            "sku": sku, "part_number": p["part_number"] or "", "description": p["description"] or "",
            "make": ex.get("MAKE", "") or "", "location": ex.get("LOCATION", "") or "",
            "kind": "import" if is_import else "local", "group": group,
            "bom": sku in bom_parents, "filter": "FILTER" in f"{p['description'] or ''} {p['part_number'] or ''}".upper(),
            "stock": _n(st), "owed": _n(ow), "on_order": _n(oo), "available": _n(available),
            "sold": _n(qty_sold), "months": months, "daily": round(float(daily), 2), "lead": int(lead),
            "safety": _n(safety), "level": round(float(level), 1), "up_to": round(float(up_to), 1), "cover": cover,
            "moq": _n(moq), "suggested": sugg, "runout_days": runout, "bridge": bridge,
            "import_qty": max(sugg - bridge, 0) if is_import else None,
            "local_suppliers": [{"party": x["party"], "rate": x["last_rate"], "date": x["last_date"], "times": x["times"]}
                                for x in local[:3]],
            "import": None if not im else {
                "supplier": im["supplier"] or "", "date": im["invoice_date"].isoformat() if im["invoice_date"] else None,
                "currency": im["currency"] or "", "price": _n(im["unit_price"]), "landed": _n(im["inr_unit"]),
                "ship_days": sd, "ship_invoices": sn},
        })
    order = {"short": 0, "regular": 1, "watch": 2}
    rows.sort(key=lambda r: (order[r["group"]], -(r["owed"] or 0) + (r["stock"] or 0), -r["daily"]))

    # On order: every open mark still waiting for goods (one whose goods all came is closed at the next In/Out read)
    waiting = [m for m in marks if got.get(m["id"], Decimal(0)) < m["qty"]]
    names = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description FROM products
           WHERE upper(sku) = ANY(%s) ORDER BY upper(sku), is_active DESC, id DESC""",
        (sorted({m["sku"] for m in waiting}),)).fetchall()} if waiting else {}
    on_list = []
    for m in waiting:
        p = names.get(m["sku"]) or {}
        arrived = got.get(m["id"], Decimal(0))
        late = (today - m["expected_date"]).days if m["expected_date"] and m["expected_date"] < today else 0
        on_list.append({"id": m["id"], "sku": m["sku"], "part_number": p.get("part_number") or "",
                        "description": p.get("description") or "", "kind": m["kind"],
                        "supplier": m["supplier"], "qty": _n(m["qty"]), "arrived": _n(arrived),
                        "left": _n(m["qty"] - arrived), "expected_date": m["expected_date"].isoformat()
                        if m["expected_date"] else None, "late_days": late, "note": m["note"], "ordered_by": m["ordered_by"],
                        "ordered_at": m["ordered_at"].astimezone().isoformat()})
    count = lambda k, g=None: sum(1 for r in rows if r["kind"] == k and (g is None or r["group"] == g))  # noqa: E731
    return {"as_of": datetime.now().astimezone().isoformat(), "settings": {**s, "days_used": days, "regular_months": regular_min},
            "rows": rows, "on_order": on_list,
            "summary": {"short": sum(1 for r in rows if r["group"] == "short"),
                        "local": count("local"), "import": count("import"),
                        "bridge": sum(1 for r in rows if r["bridge"]), "on_order": len(on_list),
                        "late": sum(1 for x in on_list if x["late_days"] > 0)}}
