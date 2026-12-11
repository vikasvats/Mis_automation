"""The live picklist links: one for the office group, one for the godown (the user's decisions of 2026-12-11).

Opened from WhatsApp WITHOUT a login: whoever has the address sees it, so it is read only, never has a price, and an
admin can make a new address (the old one stops). It shows the picklists saved in the last 30 days as a sheet, one row
per item, the newest change on top, and reads itself again: after a picklist is saved or changed nobody has to delete
or resend WhatsApp messages. An item is for the godown when its location has BH / SN / NG (as in the WhatsApp messages).
"""

from __future__ import annotations

import re
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.dashboard import _n

DAYS = 30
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


def qty_changed(it: dict[str, Any], new: Any) -> dict[str, Any]:
    """A saved picklist's item whose qty changes: what it was before TODAY's changes, for "10 (was 6)" on the link."""
    old = Decimal(str(it.get("qty") or 0))
    if old == Decimal(str(new)):
        return it
    now = datetime.now(IST)
    if _ist_day(it.get("changed_at")) == now.date() and it.get("was") is not None:
        return {**it, "changed_at": now.isoformat()}
    return {**it, "was": str(_n(old)), "changed_at": now.isoformat()}


def _ist_day(v: Any) -> date | None:
    try:
        return datetime.fromisoformat(str(v)).astimezone(IST).date()
    except ValueError:
        return None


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
    conn.commit()
    first: dict[str, datetime] = {}        # order -> when today's first picklist was saved
    for p in sorted(picks, key=lambda x: x["at"]):
        if p["pick_date"] == today:
            first.setdefault(p["order_number"].upper(), p["at"])
    groups = []
    for p in picks:
        num, mine, top = p["order_number"].upper(), [], p["at"]
        for it in p["items"] or []:
            sku = str(it.get("sku", "")).upper()
            prod = prods.get(sku) or {}
            ex, ln = prod.get("extra") or {}, lines.get((num, sku)) or {}
            loc = str(ex.get("LOCATION") or it.get("location") or "").strip()
            if (kind == "godown") != bool(GODOWN.search(loc)):
                continue
            changed = _ist_day(it.get("changed_at")) == today and it.get("was") is not None
            if changed:
                top = max(top, datetime.fromisoformat(it["changed_at"]))
            added = not changed and p["pick_date"] == today and p["at"] > first.get(num, p["at"])
            oq = it.get("order_qty")
            mine.append({
                "pick": p["id"], "order": p["order_number"], "sku": it.get("sku", ""), "qty": _n(Decimal(str(it.get("qty") or 0))),
                "was": it["was"] if changed else "", "state": "changed" if changed else "added" if added else "",
                "location": loc, "part": ln.get("part_number") or prod.get("part_number") or "",
                "repl": ex.get("REPL. NO.") or "", "description": ln.get("description") or prod.get("description") or "",
                "make": ln.get("make") or ex.get("MAKE") or "", "client": p["customer"],
                "transport": " · ".join(x for x in (p["transport"], p["manual_transport"] and "Emergency: " + p["manual_transport"]) if x),
                "city": p["city"], "req": p["customer_req"], "po": p["po_number"],
                "remark": " · ".join(x for x in (it.get("remark"), f"Order qty: {_n(Decimal(str(oq)))}" if oq else "") if x),
                "day": p["pick_date"].isoformat(), "at": p["at"].astimezone(IST).isoformat()})
        if mine:
            if p["message"]:                # the picklist's note: on its first row
                mine[0]["remark"] = " · ".join(x for x in (mine[0]["remark"], "Note: " + p["message"]) if x)
            groups.append((top, mine))
    groups.sort(key=lambda g: g[0], reverse=True)
    return [r for _, mine in groups for r in mine]
