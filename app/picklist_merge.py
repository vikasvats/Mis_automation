"""Save Picklist: more of an item already sent TODAY goes on its own Out row (the user's decision of 2026-12-11).

6 sent this morning, the order is now 10: Save Picklist changes that row of In/Out (Manual)1 from 6 to 10 instead of
adding a second row of 4. Only when that Out row
  * is dated today, * has the same SKU, client, PO and unit price, * has no invoice no. (column L),
  * counts as sent for exactly this order item, and the item has no return / replacement.
Anything else: a new Out row, as before (those goods were billed, or sent on another day).

  1. plan(): which items would change a row (old -> new qty) and which get a new one. Read only: the page shows it.
  2. save(): the page sends back the plan it showed. Anything different now: nothing is written. The new rows first
     (picklist_save.save, which can still refuse or ask), then the existing rows, through the Local Purchase form's
     script ("edit": live already). It checks the row first (the qty it had too), so a qty is never added twice.
Every change is in Edit history (with Undo), and the saved picklist follows, so "WhatsApp again" sends the new qty.
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from app.dashboard import _n, party_key
from app.sheet_edit import INOUT_TAB, ISO_DATE, MAX_QTY, EditError, _earlier, _log, _mark, _send, _user

NOTE = "Dispatch changed · more of the item, saved from the Picklist"


def _dec(v: Any) -> Decimal | None:
    return None if v is None or v == "" else Decimal(str(v))


def _changed(msg: str) -> EditError:
    return EditError(f"Nothing was saved: {msg}. The order was read again: check it and press Save again.", 409,
                     {"code": "plan_changed"})


def plan(conn, data: dict[str, Any], today: date | None = None) -> list[dict[str, Any]]:
    """One entry per item, in the same order: {row (Order_Log), sku, qty, merge: {inout_row, old, new} | None, why}.
    why = why an item already sent gets a new row ("" when nothing of it was sent yet)."""
    from app.dashboard import _order_lines
    from app.dispatch_edit import _counts_for, _w, is_dispatch
    from app.picklist_save import _check
    today = today or date.today()
    p = _check(conn, data, today)
    sent = {ln["sheet_row"]: ln for ln in _order_lines(conn)}
    cust = party_key(data.get("sheet_client") or p["customer"])
    skus = sorted({it["sku"].upper() for it in p["items"]})
    outs = [m for m in conn.execute("""SELECT * FROM stock_moves WHERE source = 'manual' AND direction = 'Out'
                                       AND upper(sku) = ANY(%s) ORDER BY sheet_row DESC""", (skus,)).fetchall()
            if is_dispatch(m)]
    by_row = {m["sheet_row"]: m for m in outs}
    todays = [m for m in outs if m["move_date"] == today]
    counts, locked = _counts_for(conn, [m["sheet_row"] for m in todays]) if todays else ({}, {})
    conn.commit()
    res, used = [], set()
    for raw, it in zip(data.get("items") or [], p["items"]):
        row, sku = raw.get("row"), it["sku"].upper()
        ln = sent.get(row) if isinstance(row, int) else None
        e = {"row": row, "sku": it["sku"], "qty": _n(it["qty"]), "merge": None, "why": ""}
        res.append(e)
        if ln is None or ln["sent"] <= 0:
            continue
        # the page's "sent" is old (this very save may have been done already): look again before adding anything
        if raw.get("sent") is not None and _dec(raw["sent"]) != ln["sent"]:
            raise _changed(f"{it['sku']} now shows {_n(ln['sent'])} sent (the page showed {_n(_dec(raw['sent']))})")

        def why_not(m) -> str:
            if m["move_date"] != today:
                return f"sent on {m['date_text']}"
            if (m["invoice_no"] or "").strip():
                return "already has an invoice no."
            if _dec(m["unit_price"]) != _dec(it["unit_price"]):
                return "the price changed"
            if m["sheet_row"] in locked:
                return "has a return / replacement"
            if (p["pick_date"] != today or m["sku"].upper() != sku or _w(m["ref"]) != _w(p["po_number"])
                    or party_key(m["party"]) != cust or m["sheet_row"] in used
                    or {c["order_row"] for c in counts.get(m["sheet_row"], [])} != {row}):
                return "the earlier Out row is not only this item's"
            return ""
        mine = sorted({r for r, _, _ in ln["takes"]} & set(by_row), reverse=True)     # the newest first
        hit = next((by_row[r] for r in mine if not why_not(by_row[r])), None)
        if hit is None:
            e["why"] = why_not(by_row[mine[0]]) if mine else ""
            continue
        new = hit["qty"] + it["qty"]
        if new > MAX_QTY:
            continue
        used.add(hit["sheet_row"])
        e["merge"] = {"inout_row": hit["sheet_row"], "old": _n(hit["qty"]), "new": _n(new)}
    return res


def _key(m: dict[str, Any]) -> tuple:
    return (m["row"], m["inout_row"], _dec(m["old"]), _dec(m["new"]))


def save(conn, pick_sheet, get_lp_sheet, data: dict[str, Any], user: dict[str, Any] | None,
         today: date | None = None) -> dict[str, Any]:
    """Save Picklist. data["merge"]: the rows the page showed as changing [{row, inout_row, old, new}]."""
    from app import picklist_save
    today = today or date.today()
    shown = data.get("merge") or []
    if not shown:
        return picklist_save.save(conn, pick_sheet, data, today)
    if len({m["row"] for m in shown}) != len(shown):
        raise EditError("Nothing was saved: an item is listed twice. Reload the page.")
    now = {e["row"]: {"row": e["row"], **e["merge"]} for e in plan(conn, data, today) if e["merge"]}
    for m in shown:
        if m["row"] not in now or _key(now[m["row"]]) != _key(m):
            raise _changed(f"In/Out row {m['inout_row']} changed since you looked")
    lp_sheet = get_lp_sheet()                     # not connected: refused before anything is written
    rest = [it for it in data["items"] if it.get("row") not in now or it["row"] not in {m["row"] for m in shown}]
    res: dict[str, Any] = {"status": "ok", "picklist": None}
    if rest:
        res = picklist_save.save(conn, pick_sheet, {**data, "items": rest}, today)
        if res.get("status") != "ok":             # asks first / the client is not in column K's list: nothing written
            return res
    try:
        res["merged"] = _top_up(conn, lp_sheet, data, shown, user)
    except EditError as exc:
        if not rest:
            raise
        res["merged"], res["merge_error"] = [], str(exc)      # the new rows are saved: say both
    return res


def _top_up(conn, sheet, data: dict[str, Any], shown: list[dict[str, Any]], user: dict[str, Any] | None) -> list[dict[str, Any]]:
    from app.local_purchase_sheet import LocalPurchaseSheetError, LocalPurchaseSheetNoAnswer
    u = _user(user)
    # the id depends on what is written: the same change sent again is done once by the script; another change is new
    rid = uuid.uuid5(uuid.UUID(str(data["request_id"])), "topup " + repr(sorted(
        (m["inout_row"], str(_n(_dec(m["old"]))), str(_n(_dec(m["new"])))) for m in shown)))
    _mark(conn, [e["id"] for e in _earlier(conn, rid) if e["status"] in ("pending", "unknown")], "failed", "sent again")
    moves = {m["sheet_row"]: m for m in conn.execute(
        "SELECT * FROM stock_moves WHERE source = 'manual' AND sheet_row = ANY(%s)",
        ([m["inout_row"] for m in shown],)).fetchall()}
    payload, ids = [], []
    with conn.transaction():
        for s in shown:
            m = moves.get(s["inout_row"])
            if m is None or m["qty"] != _dec(s["old"]):
                raise _changed(f"In/Out row {s['inout_row']} changed meanwhile")
            new = _dec(s["new"])
            expect = {"B": m["sku"], "C": "Out", "D": m["date_text"], "E": m["qty_text"], "K": m["party"],
                      "L": m["invoice_no"] or ""}
            if not ISO_DATE.match(m["ref"] or ""):     # a PO the sheet turned into a date can't be checked
                expect["J"] = m["ref"] or ""
            payload.append({"row": s["inout_row"], "expect": expect, "set": {"E": float(new)}})
            ids.append(_log(conn, rid, u, INOUT_TAB, s["inout_row"], "E", "out_qty", m["party"], m["sku"], m["qty_text"],
                            new, note=NOTE))
    _send(conn, ids, lambda: sheet.edit(str(rid), INOUT_TAB, payload), LocalPurchaseSheetNoAnswer, LocalPurchaseSheetError)
    _mark(conn, ids, "written")
    with conn.transaction():
        for s in shown:
            new = _dec(s["new"])
            conn.execute("UPDATE stock_moves SET qty = %s, qty_text = %s WHERE source = 'manual' AND sheet_row = %s",
                         (new, str(_n(new)), s["inout_row"]))
        _picklists_follow(conn, data, shown, moves)
    return [{"sku": moves[s["inout_row"]]["sku"], "inout_row": s["inout_row"], "old": s["old"], "new": s["new"]} for s in shown]


def _picklists_follow(conn, data: dict[str, Any], shown: list[dict[str, Any]], moves: dict[int, dict[str, Any]]) -> None:
    """The picklist that wrote the row says the new qty (its "over stock" mark too), and takes the transport / message
    typed now: its "WhatsApp again" is the whole, up-to-date picklist."""
    from app.dispatch_edit import _picklists
    from app.picklist_link import item_changed
    from app.stock_sync import stock_for
    raw = {it.get("row"): it for it in data.get("items") or []}
    stock = stock_for(conn, [moves[s["inout_row"]]["sku"] for s in shown])
    by_row = {s["inout_row"]: s for s in shown}
    for p in _picklists(conn, list(by_row)):
        if p["order_number"].upper() != str(data.get("order_number") or "").strip().upper():
            continue
        items, hit = list(p["items"] or []), False
        for i, it in enumerate(items[:p["rows"] or 0]):
            s = by_row.get(p["first_row"] + i)
            if s is None or str(it.get("sku", "")).upper() != moves[s["inout_row"]]["sku"].upper():
                continue
            hit = True
            more, st = raw.get(s["row"]) or {}, stock.get(moves[s["inout_row"]]["sku"].upper())
            over = st is None or _dec(more.get("qty")) > st
            items[i] = {**item_changed(it, _dec(s["new"])), "qty": str(_n(_dec(s["new"]))), "remark": (more.get("remark") or it.get("remark") or "")[:200],
                        "over": bool(it.get("over")) or over}
        if hit:
            t = {k: " ".join(str(data.get(k) or "").split())[:n] or p[k] for k, n in
                 (("customer_req", 60), ("transport", 120), ("city", 80), ("manual_transport", 120))}
            conn.execute("""UPDATE picklists SET items = %s, over_stock = %s, customer_req = %s, transport = %s, city = %s,
                            manual_transport = %s, message = %s, updated_at = now() WHERE id = %s""",
                         (json.dumps(items, default=str), any(x.get("over") for x in items), t["customer_req"],
                          t["transport"], t["city"], t["manual_transport"],
                          str(data.get("message") or "").strip()[:1000] or p["message"], p["id"]))
