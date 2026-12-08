"""Delete item / Delete whole order (the user's decision of 2026-12-08, Edit order window).

The user's answers:
  * both: one item (or several) and the whole order;
  * an item already sent: its Out rows in In/Out (Manual)1 are deleted too (the stock goes back up by that qty);
  * any staff (the same rule as editing: staff for orders of today / yesterday, an admin for any order);
  * a copy of every deleted row is kept (deleted_rows: the whole row; Edit history: who, when, what, why).

How:
  1. preview(): the rows that would go: the Order_Log rows of the items, and the In/Out rows the platform counts as
     their delivery (the same matching as "sent" everywhere: PO number + SKU first, then client + SKU). Nothing goes
     when an Out row also counts for another order's item, or the item has a return / replacement.
  2. delete(): the page sends back exactly the rows it showed (anything different: nothing is deleted, look again).
     First the Out rows (PicklistApi.gs delete_rows), then the Order_Log rows (PlatformApi.gs delete_rows). Both
     scripts check every row before deleting (if one differs, nothing is deleted) and remember the request id, so
     pressing Delete again after a lost answer never deletes twice.
  3. The platform's copies follow at once (rows deleted, the rows under them move up), and its own records of the
     deleted items go too (the punched order / its lines, the picklist items, a "won't deliver" decision): each one
     copied to deleted_rows first.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from app.dashboard import _n, _order_lines, base_sku, is_cancelled
from app.sheet_edit import (INOUT_TAB, ORDER_TAB, EditError, _earlier, _fmt, _log, _mark, _order_rows, _reason, _rid,
                            _send, _user, can_edit_order)

HOW = {"po": "PO number", "client": "client name"}


def _q(v: Any) -> str:
    return _fmt(_n(v)) if v is not None else ""


def _targets(rows: list[dict[str, Any]], want: list[int] | None, whole: bool) -> list[dict[str, Any]]:
    if whole:
        return list(rows)
    by = {r["sheet_row"]: r for r in rows}
    picked, seen = [], set()
    for x in want or []:
        if x not in by:
            raise EditError(f"Row {x} is not an item of order {rows[0]['order_number']}.")
        if x not in seen:
            seen.add(x)
            picked.append(by[x])
    if not picked:
        raise EditError("Choose the item to delete.")
    return picked


def preview(conn, order_number: str, want: list[int] | None, whole: bool, user: dict[str, Any] | None,
            today: date | None = None) -> dict[str, Any]:
    """What Delete would remove: the Order_Log rows, the In/Out Out rows of those items, the stock that comes back,
    and why it can't be done (problems; nothing is deleted then)."""
    u, today = _user(user), today or date.today()
    rows = _order_rows(conn, order_number)
    first = rows[0]
    num = first["order_number"]
    ok, why_not = can_edit_order(u, first["order_date"], today)
    targets = _targets(rows, want, whole)
    tset = {r["sheet_row"] for r in targets}
    lines = _order_lines(conn)
    takers: dict[int, list[tuple[int, str, str, Decimal]]] = defaultdict(list)   # Out row -> the items using it
    used: dict[int, dict[str, Any]] = {}
    for ln in lines:
        for orow, q, how in ln["takes"]:
            takers[orow].append((ln["sheet_row"], ln["order_number"], ln["sku"], q))
            if ln["sheet_row"] in tset:
                u_ = used.setdefault(orow, {"for": set(), "how": set(), "counted": Decimal(0)})
                u_["for"].add(ln["sheet_row"])
                u_["how"].add(how)
                u_["counted"] += q
    problems = []
    moves = {m["sheet_row"]: m for m in conn.execute(
        """SELECT * FROM stock_moves WHERE source = 'manual' AND sheet_row = ANY(%s)""", (list(used),)).fetchall()} if used else {}
    out_rows = []
    for orow in sorted(used):
        m = moves.get(orow)
        if m is None:      # the copy changed meanwhile
            problems.append(f"In/Out row {orow} is no longer in the platform's copy: look again.")
            continue
        others = [t for t in takers[orow] if t[0] not in tset]
        if others:
            o = others[0]
            problems.append(f"In/Out row {orow} ({m['sku']} × {_q(m['qty'])}, {m['date_text']}) also counts as sent for "
                            f"{o[1]} ({o[2]}, Order_Log row {o[0]}): delete or correct that row in In/Out by hand first, "
                            "or delete that item too.")
        out_rows.append({"row": orow, "sku": m["sku"], "date": m["date_text"], "qty": _n(m["qty"]),
                         "counted": _n(used[orow]["counted"]), "po": m["ref"], "party": m["party"],
                         "invoice_no": m["invoice_no"], "unit_price": _n(m["unit_price"]) if m["unit_price"] is not None else None,
                         "for_rows": sorted(used[orow]["for"]),
                         "how": " / ".join(HOW.get(h, h) for h in sorted(used[orow]["how"]))})
    # a return or a replacement of an item: those records need the item (cancel the return first)
    skus = {base_sku(r["sku"]) for r in targets}
    for r in conn.execute("""SELECT id, items, status FROM order_returns WHERE upper(order_number) = upper(%s)
                             AND status <> 'cancelled'""", (num,)).fetchall():
        hit = sorted({it.get("sku", "") for it in r["items"] if base_sku(it.get("sku", "")) in skus})
        if hit:
            problems.append(f"{', '.join(hit)} {'has' if len(hit) == 1 else 'have'} a return (RETURN-{num}, "
                            f"{r['status']}): it can't be deleted while the return is open.")
    for r in conn.execute("""SELECT id, items, status FROM order_replacements WHERE upper(order_number) = upper(%s)
                             AND status = 'sent'""", (num,)).fetchall():
        hit = sorted({it.get("was_sku") or it.get("sku", "") for it in r["items"]
                      if base_sku(it.get("was_sku") or it.get("sku", "")) in skus})
        if hit:
            problems.append(f"{', '.join(hit)} {'was' if len(hit) == 1 else 'were'} replaced (REPLACE-{num}): it can't "
                            "be deleted.")
    conn.commit()
    back: dict[str, Decimal] = defaultdict(Decimal)
    for o in out_rows:
        back[o["sku"]] += Decimal(str(o["qty"] or 0))
    return {"order_number": num, "customer": first["customer"], "po_number": first["po_number"], "whole": whole,
            "can_delete": ok, "why_not": why_not,
            "items": [{"row": r["sheet_row"], "sku": r["sku"], "part_number": r["part_number"], "description": r["description"],
                       "qty": _n(r["ordered_qty"]), "unit_price": _n(r["unit_price"]), "status": r["status"] or "",
                       "cancelled": is_cancelled(r)} for r in targets],
            "remaining": len(rows) - len(targets),
            "out_rows": out_rows, "stock_back": [{"sku": k, "qty": _n(v)} for k, v in sorted(back.items())],
            "problems": problems}


# --------------------------------------------------------------------------- the platform's copies follow
def _keep(conn, rid: uuid.UUID, u: dict[str, Any], what: str, row: int | None, ref: str, sku: str, data: dict[str, Any],
          reason: str) -> None:
    conn.execute("""INSERT INTO deleted_rows (username, request_id, what, sheet_row, ref, sku, data, reason)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                 (u["username"], rid, what, row, ref[:80], (sku or "")[:40], json.dumps(data, default=str), reason[:500]))


# SQL: how many of the deleted rows (%s) are above this row: it moves up by that many
BELOW = "(SELECT count(*) FROM unnest(%s::int[]) d WHERE d < {col})"


def _close_inout(conn, gone: list[int]) -> None:
    """In/Out (Manual)1 rows deleted: the copy loses them and every row under them moves up (as in the sheet); the
    platform's records of In/Out rows (picklists, returns, replacements) keep pointing at the right rows."""
    conn.execute("DELETE FROM stock_moves WHERE source = 'manual' AND sheet_row = ANY(%s)", (gone,))
    conn.execute("UPDATE stock_moves SET sheet_row = sheet_row - " + BELOW.format(col="stock_moves.sheet_row") +
                 " WHERE source = 'manual' AND sheet_row > %s", (gone, min(gone)))
    for t in ("picklists", "order_returns", "order_replacements"):
        conn.execute(f"UPDATE {t} SET first_row = first_row - " + BELOW.format(col=f"{t}.first_row") +
                     " WHERE first_row > %s", (gone, min(gone)))


def _close_orderlog(conn, gone: list[int]) -> None:
    conn.execute("DELETE FROM order_log_lines WHERE sheet_row = ANY(%s)", (gone,))
    # sheet_row is the key: moved in two steps (through negative numbers) so two rows never share a number
    conn.execute("UPDATE order_log_lines SET sheet_row = -(sheet_row - " + BELOW.format(col="order_log_lines.sheet_row") +
                 ") WHERE sheet_row > %s", (gone, min(gone)))
    conn.execute("UPDATE order_log_lines SET sheet_row = -sheet_row WHERE sheet_row < 0")
    conn.execute("UPDATE orders SET sheet_first_row = sheet_first_row - " + BELOW.format(col="orders.sheet_first_row") +
                 " WHERE sheet_first_row > %s", (gone, min(gone)))


def _drop_picklist_items(conn, rid, u, num: str, gone: dict[int, str], reason: str) -> None:
    """The picklists of this order lose the items whose Out rows were deleted (row = first_row + the item's place);
    a picklist left with no item goes. gone: {In/Out row: SKU}, row numbers from BEFORE the delete."""
    for p in conn.execute("""SELECT * FROM picklists WHERE upper(order_number) = upper(%s) AND first_row IS NOT NULL""",
                          (num,)).fetchall():
        items = p["items"] or []
        keep = [it for i, it in enumerate(items)
                if not (i < (p["rows"] or 0) and str(gone.get(p["first_row"] + i, "")).upper() == str(it.get("sku", "")).upper())]
        if len(keep) == len(items):
            continue
        _keep(conn, rid, u, "picklists", p["first_row"], num, "", dict(p), reason)
        if keep:
            conn.execute("UPDATE picklists SET items = %s, rows = %s, updated_at = now() WHERE id = %s",
                         (json.dumps(keep, default=str), len(keep), p["id"]))
        else:
            conn.execute("DELETE FROM picklists WHERE id = %s", (p["id"],))


def _drop_platform_records(conn, rid, u, num: str, deleted: list[dict[str, Any]], whole: bool, reason: str) -> None:
    """The punched order (orders + order_lines) and the "won't deliver" decisions follow the deleted Order_Log rows."""
    if whole:
        for o in conn.execute("SELECT * FROM orders WHERE upper(order_number) = upper(%s)", (num,)).fetchall():
            lines = conn.execute("SELECT * FROM order_lines WHERE order_id = %s ORDER BY line_no", (o["id"],)).fetchall()
            _keep(conn, rid, u, "orders", o["sheet_first_row"], num, "", {"order": dict(o), "lines": lines}, reason)
            conn.execute("DELETE FROM orders WHERE id = %s", (o["id"],))      # its lines go with it
        for p in conn.execute("SELECT * FROM picklists WHERE upper(order_number) = upper(%s)", (num,)).fetchall():
            _keep(conn, rid, u, "picklists", p["first_row"], num, "", dict(p), reason)
            conn.execute("DELETE FROM picklists WHERE id = %s", (p["id"],))
    else:
        for r in deleted:
            ln = conn.execute(
                """SELECT l.*, o.sheet_first_row FROM order_lines l JOIN orders o ON o.id = l.order_id
                   WHERE upper(o.order_number) = upper(%s) AND o.status = 'sent' AND upper(l.sku) = upper(%s)
                   ORDER BY (l.received_qty = %s) DESC, l.line_no LIMIT 1""", (num, r["sku"], r["ordered_qty"])).fetchone()
            if ln:
                _keep(conn, rid, u, "order_lines", r["sheet_row"], num, r["sku"], dict(ln), reason)
                conn.execute("DELETE FROM order_lines WHERE id = %s", (ln["id"],))
        for o in conn.execute("""SELECT o.* FROM orders o WHERE upper(o.order_number) = upper(%s) AND o.status = 'sent'
                                 AND NOT EXISTS (SELECT 1 FROM order_lines l WHERE l.order_id = o.id)""", (num,)).fetchall():
            _keep(conn, rid, u, "orders", o["sheet_first_row"], num, "", {"order": dict(o), "lines": []}, reason)
            conn.execute("DELETE FROM orders WHERE id = %s", (o["id"],))
    left = {base_sku(r["sku"]) for r in conn.execute(
        "SELECT sku FROM order_log_lines WHERE upper(order_number) = upper(%s)", (num,)).fetchall()}
    for d in conn.execute("SELECT * FROM order_line_decisions WHERE upper(order_number) = upper(%s)", (num,)).fetchall():
        if base_sku(d["sku"]) not in left:
            _keep(conn, rid, u, "order_line_decisions", None, num, d["sku"], dict(d), reason)
            conn.execute("DELETE FROM order_line_decisions WHERE order_number = %s AND sku = %s", (d["order_number"], d["sku"]))


# --------------------------------------------------------------------------- delete
def _summary_ol(r: dict[str, Any]) -> str:
    return (f"{r['sku']} · {r['description'] or r['part_number']} · qty {_q(r['ordered_qty'])} @ {_q(r['unit_price'])} · "
            f"client {r['customer']} · PO {r['po_number']}" + (f" · {r['status']}" if r["status"] else ""))


def _summary_out(m: dict[str, Any]) -> str:
    return (f"Out {m['sku']} × {_q(m['qty'])} on {m['date_text']} · PO {m['ref']} · client {m['party']}"
            + (f" · invoice {m['invoice_no']}" if m["invoice_no"] else "")
            + (f" · ₹{_q(m['unit_price'])}" if m["unit_price"] is not None else ""))


def delete(conn, get_order_sheet, get_pick_sheet, body: dict[str, Any], user: dict[str, Any] | None,
           today: date | None = None) -> dict[str, Any]:
    """body: {request_id, order_number, rows: [Order_Log rows] | whole: true, reason, note, out_rows: [the In/Out rows
    shown], confirm_rows: [the Order_Log rows shown]}. The Out rows go first, then the Order_Log rows."""
    from app.local_purchase_sheet import LocalPurchaseSheetError
    from app.order_sheet import OrderSheetError, OrderSheetNoAnswer
    from app.picklist_sheet import KitSheetNoAnswer
    u, today = _user(user), today or date.today()
    rid = _rid(body.get("request_id"))
    rid_out, rid_ol = uuid.uuid5(rid, "inout"), uuid.uuid5(rid, "orderlog")
    whole = bool(body.get("whole"))
    label, why = _reason(body.get("reason"), body.get("note"), whole_order=whole)
    reason = ("Whole order deleted: " if whole else "Deleted: ") + label + (f" · {why}" if why else "")
    earlier_out, earlier_ol = _earlier(conn, rid_out), _earlier(conn, rid_ol)
    if any(e["status"] == "written" for e in earlier_ol):
        return {"status": "ok", "order_rows": 0, "out_rows": 0, "already": True}
    out_done = any(e["status"] == "written" for e in earlier_out)
    num_in = str(body.get("order_number") or "").strip()
    try:
        p = preview(conn, num_in, body.get("rows"), whole, user, today)
    except EditError as exc:
        unsure = [e["id"] for e in earlier_ol if e["status"] in ("pending", "unknown")]
        if exc.status_code == 404 and unsure:   # the rows were deleted after all (the answer was lost): the copy says so
            _mark(conn, unsure, "written", "seen gone from the sheet after a lost answer")
            return {"status": "ok", "order_rows": 0, "out_rows": 0, "already": True}
        raise
    if not p["can_delete"]:
        raise EditError(p["why_not"], 403)
    if p["problems"]:
        raise EditError("Nothing was deleted: " + " ".join(p["problems"]))
    num = p["order_number"]
    # what the user saw is what goes: any difference (a row sent or typed meanwhile) -> nothing is deleted
    shown_out = sorted(int(x) for x in body.get("out_rows") or [])
    shown_ol = sorted(int(x) for x in body.get("confirm_rows") or [])
    now_out, now_ol = sorted(o["row"] for o in p["out_rows"]), sorted(i["row"] for i in p["items"])
    if not earlier_out and not earlier_ol and (shown_out != now_out or shown_ol != now_ol):
        raise EditError("Nothing was deleted: the rows to delete changed since you looked (something was sent or "
                        "changed meanwhile). Look at the list again and press Delete again.", 409, {"code": "changed"})
    out = {"status": "ok", "order_rows": 0, "out_rows": 0}

    # 1) the Out rows in In/Out (Manual)1
    unsure_out = [e["id"] for e in earlier_out if e["status"] in ("pending", "unknown")]
    if not out_done and not p["out_rows"] and unsure_out:   # deleted after all: the copy (read again since) has no such rows
        _mark(conn, unsure_out, "written", "seen gone from the sheet after a lost answer")
    elif not out_done and p["out_rows"]:
        _mark(conn, unsure_out, "failed", "sent again")
        moves = {m["sheet_row"]: m for m in conn.execute(
            "SELECT * FROM stock_moves WHERE source = 'manual' AND sheet_row = ANY(%s)", (now_out,)).fetchall()}
        payload, ids = [], []
        with conn.transaction():
            for row in now_out:
                m = moves[row]
                payload.append({"row": row, "expect": {"B": m["sku"], "C": m["direction"], "E": m["qty_text"],
                                                       "J": m["ref"], "K": m["party"]}})
                ids.append(_log(conn, rid_out, u, INOUT_TAB, row, "", "deleted", num, m["sku"], _summary_out(m), "",
                                note=reason))
        sheet = get_pick_sheet()
        _send(conn, ids, lambda: sheet.delete_rows(str(rid_out), payload), KitSheetNoAnswer, LocalPurchaseSheetError)
        _mark(conn, ids, "written")
        with conn.transaction():
            for row in now_out:
                _keep(conn, rid, u, INOUT_TAB, row, num, moves[row]["sku"], dict(moves[row]), reason)
            _drop_picklist_items(conn, rid, u, num, {r: moves[r]["sku"] for r in now_out}, reason)
            _close_inout(conn, now_out)
        out["out_rows"] = len(now_out)

    # 2) the Order_Log rows
    rows = {r["sheet_row"]: r for r in _order_rows(conn, num)}
    gone = [rows[i["row"]] for i in p["items"]]
    _mark(conn, [e["id"] for e in earlier_ol if e["status"] in ("pending", "unknown")], "failed", "sent again")
    payload, ids = [], []
    with conn.transaction():
        for r in gone:
            payload.append({"row": r["sheet_row"], "expect": {"B": r["order_number"], "H": r["sku"], "L": _q(r["ordered_qty"])}})
            ids.append(_log(conn, rid_ol, u, ORDER_TAB, r["sheet_row"], "", "deleted", num, r["sku"], _summary_ol(r), "",
                            note=reason))
    sheet = get_order_sheet()
    try:
        _send(conn, ids, lambda: sheet.delete_rows(str(rid_ol), payload), OrderSheetNoAnswer, OrderSheetError)
    except EditError as exc:
        if out["out_rows"] or out_done:
            raise EditError(f"The Out rows were deleted from In/Out, but the Order_Log rows were NOT: {exc} "
                            "Press Delete again to finish (it never deletes anything twice).", exc.status_code, exc.extra) from None
        raise
    _mark(conn, ids, "written")
    with conn.transaction():
        for r in gone:
            _keep(conn, rid, u, ORDER_TAB, r["sheet_row"], num, r["sku"], dict(r), reason)
        _close_orderlog(conn, [r["sheet_row"] for r in gone])
        _drop_platform_records(conn, rid, u, num, gone, whole or len(gone) == len(rows), reason)
    out["order_rows"] = len(gone)
    return out
