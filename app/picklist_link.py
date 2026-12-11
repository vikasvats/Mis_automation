"""The live picklist links: one for the office group, one for the godown (the user's decisions of 2026-12-11).

Opened from WhatsApp WITHOUT a login: whoever has the address sees it, so it is read only, never has a price, and an
admin can make a new address (the old one stops). It shows the picklists saved in the last 30 days as a sheet, one row
per item, the newest change on top, with the qty In/Out has now (a row deleted in the sheet is crossed out), and reads itself again: after a picklist is saved or changed nobody has to delete
or resend WhatsApp messages. An item is for the godown when its location has BH / SN / NG (as in the WhatsApp messages).
"""

from __future__ import annotations

import re
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.dashboard import _n, party_key

DAYS = 30
NEAR = timedelta(days=3)      # an Out row typed again by hand a few days from the picklist is still its row
KINDS = ("office", "godown")
TOKEN = re.compile(r"^[a-f0-9]{32}$")
PUBLIC_PATH = re.compile(r"^/live-picklist/[a-f0-9]{32}(/data)?$")     # the login gate lets only these through
GODOWN = re.compile(r"BH|SN|NG", re.I)                                  # the page's isGodown()
IST = timezone(timedelta(hours=5, minutes=30))


def links(conn) -> dict[str, str]:
    rows = conn.execute("SELECT kind, token FROM picklist_links").fetchall()
    conn.commit()
    return {r["kind"]: f"/live-picklist/{r['token']}" for r in rows}


def renew(conn, kind: str, username: str) -> str:
    """A new address; the old one stops working at once."""
    with conn.transaction():
        conn.execute("UPDATE picklist_links SET token = %s, changed_at = now(), changed_by = %s WHERE kind = %s",
                     (secrets.token_hex(16), username, kind))
    return links(conn)[kind]


def kind_of(conn, token: str) -> str | None:
    if not TOKEN.match(token):
        return None
    r = conn.execute("SELECT kind FROM picklist_links WHERE token = %s", (token,)).fetchone()
    conn.commit()
    return r["kind"] if r else None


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
    want = [(p, i, it) for p in picks if p["at"] < upto for i, it in enumerate(p["items"] or [])]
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


def rows(conn, kind: str, today: date | None = None) -> list[dict[str, Any]]:
    """The sheet: one row per item of the picklists of the last 30 days that is for this group."""
    today = today or datetime.now(IST).date()
    picks = conn.execute("""SELECT *, coalesce(sent_at, created_at) AS at FROM picklists WHERE status = 'sent'
                            AND pick_date >= %s""", (today - timedelta(days=DAYS),)).fetchall()
    skus = sorted({str(it.get("sku", "")).upper() for p in picks for it in p["items"] or []})
    prods = {r["key"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS key, part_number, description, extra FROM products
           WHERE upper(sku) = ANY(%s) ORDER BY upper(sku), is_active DESC, id DESC""", (skus,)).fetchall()}
    lines = {(r["num"], r["sku"].upper()): r for r in conn.execute(
        """SELECT upper(order_number) AS num, sku, part_number, description, make FROM order_log_lines
           WHERE upper(order_number) = ANY(%s)""", (sorted({p["order_number"].upper() for p in picks}),)).fetchall()}
    sheet = _in_sheet(conn, picks)
    conn.commit()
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
            if (kind == "godown") != bool(GODOWN.search(loc)):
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
            mine.append({
                "pick": p["id"], "order": p["order_number"], "sku": it.get("sku", ""), "qty": _n(qty),
                "was": was, "state": "gone" if gone else "changed" if changed else "added" if added else "",
                "location": loc, "part": ln.get("part_number") or prod.get("part_number") or "",
                "repl": ex.get("REPL. NO.") or "", "description": ln.get("description") or prod.get("description") or "",
                "make": ln.get("make") or ex.get("MAKE") or "", "client": p["customer"],
                "transport": " · ".join(x for x in (p["transport"], p["manual_transport"] and "Emergency: " + p["manual_transport"]) if x),
                "city": p["city"], "req": p["customer_req"], "po": p["po_number"],
                "remark": " · ".join(x for x in (it.get("remark"), f"Order qty: {_n(Decimal(str(oq)))}" if oq else "") if x),
                "day": (today if changed else p["pick_date"]).isoformat(), "at": p["at"].astimezone(IST).isoformat()})
        if mine:
            if p["message"]:                # the picklist's note: on its first row
                mine[0]["remark"] = " · ".join(x for x in (mine[0]["remark"], "Note: " + p["message"]) if x)
            groups.append((top, mine))
    groups.sort(key=lambda g: g[0], reverse=True)
    return [r for _, mine in groups for r in mine]
