"""The live picklist links: one for each warehouse (office, Godown Bhalaswa, ...: the user's decisions of 2026-12-11).

Opened from WhatsApp WITHOUT a login: whoever has the address sees it, so it is read only, never has a price, and an
admin can make a new address (the old one stops). It shows the picklists saved in the last 30 days as a sheet, one row
per item, the newest change on top, with the qty In/Out has now (a row deleted in the sheet is crossed out) and what
the warehouse picked (app/warehouse.py), and reads itself again: after a picklist is saved or changed nobody has to
delete or resend WhatsApp messages. An item is for the warehouse one of whose codes is in its location.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.dashboard import _n, party_key

DAYS = 30
NEAR = timedelta(days=3)      # an Out row typed again by hand a few days from the picklist is still its row
TOKEN = re.compile(r"^[a-f0-9]{32}$")
PUBLIC_PATH = re.compile(r"^/live-picklist/[a-f0-9]{32}(/data)?$")     # the login gate lets only these through
IST = timezone(timedelta(hours=5, minutes=30))


def warehouses(conn, inactive: bool = False) -> list[dict[str, Any]]:
    """The warehouses, the default one (Office) first."""
    return conn.execute("SELECT * FROM warehouses WHERE is_active OR %s ORDER BY is_active DESC, is_default DESC, id",
                        (inactive,)).fetchall()


def place(location: str, whs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The warehouse of a location: the longest code found in it, else the default one (the page's whOf())."""
    loc = location.upper()
    hits = [(len(c), w) for w in whs for c in w["codes"] if c in loc]
    if hits:
        return max(hits, key=lambda h: h[0])[1]
    return next((w for w in whs if w["is_default"]), None)


def link_path(w: dict[str, Any]) -> str:
    return f"/live-picklist/{w['token']}"


def links(conn) -> list[dict[str, Any]]:
    out = [{"id": w["id"], "name": w["name"], "codes": w["codes"], "default": w["is_default"], "group": w["wa_group"],
            "path": link_path(w)} for w in warehouses(conn)]
    conn.commit()
    return out


def share_path(conn) -> str:
    """The ONE link of every warehouse (migration 047)."""
    r = conn.execute("SELECT token FROM picklist_share WHERE id = 1").fetchone()
    return f"/live-picklist/{r['token']}" if r else ""


def new_share(conn, by: str) -> None:
    """A new address for the one link; the old one stops at once, and so do the old Office / Godown links."""
    conn.execute("UPDATE warehouses SET token = replace(gen_random_uuid()::text, '-', '')")
    conn.execute("""INSERT INTO picklist_share (id, token, changed_by) VALUES (1, replace(gen_random_uuid()::text, '-', ''), %s)
                    ON CONFLICT (id) DO UPDATE SET token = EXCLUDED.token, changed_at = now(), changed_by = EXCLUDED.changed_by""", (by,))
    conn.commit()


def start_day(conn) -> date:
    """The first day of the live link: when the first warehouse was made (2026-12-12 on the VPS)."""
    return min(w["created_at"] for w in warehouses(conn, inactive=True)).astimezone(IST).date()


def is_share(conn, token: str) -> bool:
    if not TOKEN.match(token):
        return False
    ok = conn.execute("SELECT 1 FROM picklist_share WHERE token = %s", (token,)).fetchone() is not None
    conn.commit()
    return ok


def old_link(conn, token: str) -> bool:
    """An Office / Godown link sent before there was one link (also of a closed warehouse): it goes on to the one link."""
    if not TOKEN.match(token):
        return False
    ok = conn.execute("SELECT 1 FROM warehouses WHERE token = %s", (token,)).fetchone() is not None
    conn.commit()
    return ok


def warehouse_of(conn, token: str) -> dict[str, Any] | None:
    if not TOKEN.match(token):
        return None
    w = conn.execute("SELECT * FROM warehouses WHERE token = %s AND is_active", (token,)).fetchone()
    conn.commit()
    return w


def item_changed(it: dict[str, Any], qty: Any, sku: str | None = None) -> dict[str, Any]:
    """A saved picklist's item whose qty / SKU changes: what it was before TODAY's changes, for "10 (was 6)" on the
    link. Put back to what it was: no mark."""
    old, new = Decimal(str(it.get("qty") or 0)), Decimal(str(qty))
    old_sku = str(it.get("sku", "")).upper()
    new_sku = (sku or old_sku).upper()
    if (old, old_sku) == (new, new_sku):
        return it
    now = datetime.now(IST)
    res = {k: v for k, v in it.items() if k not in ("was", "was_sku", "changed_at")}
    if _ist_day(it.get("changed_at")) == now.date() and it.get("was") is not None:
        old, old_sku = Decimal(str(it["was"])), str(it.get("was_sku") or old_sku).upper()
    if (old, old_sku) == (new, new_sku):
        return res
    return {**res, "was": str(_n(old)), "was_sku": old_sku, "changed_at": now.isoformat()}


def _w(v: Any) -> str:
    return re.sub(r"\W", "", str(v or "")).upper()


def _ist_day(v: Any) -> date | None:
    try:
        return datetime.fromisoformat(str(v)).astimezone(IST).date()
    except ValueError:
        return None


def _in_sheet(conn, picks: list[dict[str, Any]]) -> dict[tuple[int, int], Decimal | None]:
    """{(picklist, item's place): the qty its Out row in In/Out has NOW, None = no such row any more}. The rows can be
    changed / deleted by hand in the sheet. A picklist saved after the last read of In/Out is not in here yet."""
    st = conn.execute("SELECT last_ok_at FROM sync_status WHERE name = 'moves'").fetchone()
    if not st or not st["last_ok_at"]:
        return {}
    upto = st["last_ok_at"] - timedelta(minutes=3)            # saved while that read was running: wait for the next
    want = [(p, i, it) for p in picks if p["at"] < upto for i, it in enumerate(p["items"] or [])
            if not it.get("changed_at") or datetime.fromisoformat(it["changed_at"]) < upto]
    if not want:
        return {}
    pool: dict[str, list[dict[str, Any]]] = {}
    for m in conn.execute("""SELECT sheet_row, upper(sku) AS sku, move_date, qty, ref, party FROM stock_moves
                             WHERE source = 'manual' AND direction = 'Out' AND upper(sku) = ANY(%s) AND move_date >= %s
                             ORDER BY sheet_row""", (sorted({str(it.get("sku", "")).upper() for _, _, it in want}),
                                                     min(p["pick_date"] for p, _, _ in want) - NEAR)).fetchall():
        m["left"], m["pk"], m["po"] = True, party_key(m["party"] or ""), _w(m["ref"])
        pool.setdefault(m["sku"], []).append(m)

    def same(p, m) -> bool:
        return _w(p["po_number"]) == m["po"] or m["pk"] in (party_key(p["customer"] or ""), party_key(p["sheet_client"] or ""))
    res: dict[tuple[int, int], Decimal | None] = {(p["id"], i): None for p, i, _ in want}
    # the surest match first, each Out row for one item only: same day + qty, same day, then a few days apart (redone)
    for ok in (lambda p, it, m: m["move_date"] == p["pick_date"] and m["qty"] == Decimal(str(it.get("qty") or 0)),
               lambda p, it, m: m["move_date"] == p["pick_date"],
               lambda p, it, m: abs(m["move_date"] - p["pick_date"]) <= NEAR):
        for p, i, it in sorted(want, key=lambda w: (w[0]["at"], w[1])):
            if res[(p["id"], i)] is not None:
                continue
            m = next((m for m in pool.get(str(it.get("sku", "")).upper(), []) if m["left"] and same(p, m) and ok(p, it, m)), None)
            if m:
                m["left"], res[(p["id"], i)] = False, m["qty"] or Decimal(0)
    return res


def rows(conn, wid: int, today: date | None = None) -> list[dict[str, Any]]:
    """The sheet of one warehouse's live link."""
    res = _rows(conn, wid, today or datetime.now(IST).date())
    conn.commit()
    return res


def _rows(conn, wid: int | None, today: date) -> list[dict[str, Any]]:
    """One row per item of the picklists of the last 30 days (wid None = of every warehouse). No commit in here."""
    whs = warehouses(conn)
    # the link starts on the day the warehouses began marking: older picklists are not shown at all (nothing is deleted)
    start = start_day(conn)
    picks = conn.execute("""SELECT *, coalesce(sent_at, created_at) AS at FROM picklists WHERE status = 'sent'
                            AND pick_date >= %s""", (max(today - timedelta(days=DAYS), start),)).fetchall()
    skus = sorted({str(it.get("sku", "")).upper() for p in picks for it in p["items"] or []})
    prods = {r["key"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS key, part_number, description, extra FROM products
           WHERE upper(sku) = ANY(%s) ORDER BY upper(sku), is_active DESC, id DESC""", (skus,)).fetchall()}
    stock = {r["sku"]: r["closing_stock"] for r in conn.execute(
        "SELECT upper(sku) AS sku, closing_stock FROM product_stock WHERE upper(sku) = ANY(%s)", (skus,)).fetchall()}
    # the client's own part no. of an item: from its price list, else from its saved quotations
    pkeys = sorted({k for p in picks for k in (party_key(p["customer"] or ""), party_key(p["sheet_client"] or "")) if k})
    cust: dict[tuple[str, str], str] = {}
    for r in conn.execute("""SELECT party_key, upper(sku) AS sku, client_part, 1 AS o FROM quote_client_parts
                             WHERE party_key = ANY(%s) AND upper(sku) = ANY(%s) AND client_part <> ''
                             UNION ALL SELECT party_key, upper(sku), client_part, 2 FROM price_list
                             WHERE party_key = ANY(%s) AND upper(sku) = ANY(%s) AND client_part <> '' ORDER BY o""",
                          (pkeys, skus, pkeys, skus)).fetchall():
        cust[(r["party_key"], r["sku"])] = r["client_part"]        # the price list (read last) wins
    lines = {(r["num"], r["sku"].upper()): r for r in conn.execute(
        """SELECT upper(order_number) AS num, sku, part_number, description, make FROM order_log_lines
           WHERE upper(order_number) = ANY(%s)""", (sorted({p["order_number"].upper() for p in picks}),)).fetchall()}
    sheet = _in_sheet(conn, picks)
    first: dict[str, datetime] = {}        # order -> when today's first picklist was saved
    for p in sorted(picks, key=lambda x: x["at"]):
        if p["pick_date"] == today:
            first.setdefault(p["order_number"].upper(), p["at"])
    groups = []
    for p in picks:
        num, mine, top = p["order_number"].upper(), [], p["at"]
        for i, it in enumerate(p["items"] or []):
            sku = str(it.get("sku", "")).upper()
            prod = prods.get(sku) or {}
            ex, ln = prod.get("extra") or {}, lines.get((num, sku)) or {}
            loc = str(ex.get("LOCATION") or it.get("location") or "").strip()
            w = place(loc, whs)
            if w is None or (wid is not None and w["id"] != wid):
                continue
            qty, was = Decimal(str(it.get("qty") or 0)), ""
            changed = _ist_day(it.get("changed_at")) == today and it.get("was") is not None
            if changed:
                other = str(it.get("was_sku") or sku).upper()
                was = it["was"] if other == sku else f"{other} × {it['was']}"
            now = sheet.get((p["id"], i), qty)                 # what In/Out says: the sheet can be changed by hand
            gone = now is None
            if not gone and now != qty:
                if p["pick_date"] == today and not changed:
                    changed, was = True, str(_n(qty))
                qty = now
                if was == str(_n(qty)):
                    changed, was = False, ""
            if gone:
                changed, was = False, ""
            if changed and it.get("changed_at"):
                top = max(top, datetime.fromisoformat(it["changed_at"]))
            added = not gone and not changed and p["pick_date"] == today and p["at"] > first.get(num, p["at"])
            oq = it.get("order_qty")
            # "not in stock": the stock was less than the qty when the office saved it (In/Out lowers the stock at
            # once, so the stock of now can't tell: the goods are still on the shelf until they are picked)
            saved = it.get("stock")
            st = Decimal(str(saved)) if saved not in (None, "") else stock.get(sku)
            pk2 = party_key(p["customer"] or ""), party_key(p["sheet_client"] or "")
            mine.append({
                "pick": p["id"], "wid": w["id"], "tracked": p["pick_date"] >= start, "order": p["order_number"], "sku": it.get("sku", ""), "qty": _n(qty),
                "was": was, "state": "gone" if gone else "changed" if changed else "added" if added else "",
                "location": loc, "part": ln.get("part_number") or prod.get("part_number") or "",
                "repl": ex.get("REPL. NO.") or "", "description": ln.get("description") or prod.get("description") or "",
                "make": ln.get("make") or ex.get("MAKE") or "", "client": p["customer"],
                "transport": " · ".join(x for x in (p["transport"], p["manual_transport"] and "Emergency: " + p["manual_transport"]) if x),
                "city": p["city"], "req": p["customer_req"], "po": p["po_number"],
                "date": p["pick_date"].isoformat(), "cust": cust.get((pk2[0], sku)) or cust.get((pk2[1], sku)) or "",
                "stock": None if st is None else _n(st), "short": bool(it.get("over")) or (st is not None and st < qty),
                "remark": " · ".join(x for x in (it.get("remark"), f"Order qty: {_n(Decimal(str(oq)))}" if oq else "") if x),
                "day": (today if changed else p["pick_date"]).isoformat(), "at": p["at"].astimezone(IST).isoformat()})
        if mine:
            if p["message"]:                # the picklist's note: on its first row
                mine[0]["remark"] = " · ".join(x for x in (mine[0]["remark"], "Note: " + p["message"]) if x)
            groups.append((top, mine))
    _picked(conn, groups, whs, wid, today)
    groups.sort(key=lambda g: g[0], reverse=True)
    return [r for _, mine in groups for r in mine]


def _picked(conn, groups: list[tuple[datetime, list[dict[str, Any]]]], whs: list[dict[str, Any]], wid: int | None,
            today: date) -> None:
    """Adds to every row what was picked and what is left to pick (minus = to put back), and a row for something picked
    that is not on any picklist any more (the item's SKU changed, the order deleted): it must be put back."""
    got = {(r["picklist_id"], r["sku"]): r for r in conn.execute(
        """SELECT picklist_id, sku, sum(qty) AS qty, max(at) AS at, max(order_number) AS num, max(customer) AS customer
           FROM warehouse_picks WHERE undone_at IS NULL GROUP BY 1, 2 HAVING sum(qty) <> 0 OR max(at) > now() - interval '40 days'""").fetchall()}
    need: dict[tuple[int, str], Decimal] = {}
    for _, mine in groups:
        for r in mine:
            k = (r["pick"], r["sku"].upper())
            need[k] = need.get(k, Decimal(0)) + (Decimal(0) if r["state"] == "gone" else Decimal(str(r["qty"])))
    for _, mine in groups:
        for r in mine:
            k = (r["pick"], r["sku"].upper())
            done = got[k]["qty"] if k in got else Decimal(0)
            left = need[k] - done if r["tracked"] else Decimal(0)
            r["picked"], r["left"] = _n(done), _n(Decimal(0) if r["state"] == "gone" and need[k] > 0 else left)
    # picked, but the item is nowhere now
    there: dict[int, set[str]] = {}
    for p in conn.execute("SELECT id, items FROM picklists WHERE status = 'sent' AND id = ANY(%s)",
                          ([pid for pid, _ in got],)).fetchall():
        there[p["id"]] = {str(it.get("sku", "")).upper() for it in p["items"] or []}
    lost = [(k, g) for k, g in got.items() if g["qty"] > 0 and k[1] not in there.get(k[0], set())
            and g["at"].astimezone(IST).date() >= today - timedelta(days=DAYS)]
    for (pid, sku), g in lost:
        prod = conn.execute("""SELECT part_number, description, extra FROM products WHERE upper(sku) = %s
                               ORDER BY is_active DESC, id DESC LIMIT 1""", (sku,)).fetchone() or {}
        ex = prod.get("extra") or {}
        w = place(str(ex.get("LOCATION") or ""), whs)
        if w is None or (wid is not None and w["id"] != wid):
            continue
        row = {"pick": pid, "wid": w["id"], "tracked": True, "order": g["num"], "sku": sku, "qty": 0, "was": "", "state": "gone",
               "date": g["at"].astimezone(IST).date().isoformat(), "cust": "", "stock": None, "short": False,
               "location": str(ex.get("LOCATION") or ""), "part": prod.get("part_number") or "", "repl": "",
               "description": prod.get("description") or "", "make": ex.get("MAKE") or "", "client": g["customer"],
               "transport": "", "city": "", "req": "", "po": "", "remark": "", "day": today.isoformat(),
               "at": g["at"].astimezone(IST).isoformat(), "picked": _n(g["qty"]), "left": _n(-g["qty"])}
        for _, mine in groups:
            if mine[0]["pick"] == pid:
                mine.append(row)
                break
        else:
            groups.append((g["at"], [row]))
