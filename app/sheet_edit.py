"""Edits from the platform (the user's decision of 2026-11-26): punched orders (Order_Log) and the invoice no. of a
NEED INVOICE purchase (In/Out (Manual)1).

Rules:
  * Google Sheets stay the master. The platform changes them only through the sheets' own scripts (PlatformApi.gs,
    LocalPurchaseApi.gs). Those check every row first: if the sheet no longer has the values the platform expects
    (someone changed it meanwhile, rows moved), NOTHING is written and the order is read again.
  * Cancel keeps the item: "CANCELLED by X on dd/mm/yyyy" in Order_Log column O. Rows are really deleted only by
    Delete item / Delete whole order (app/order_delete.py, the user's decision of 2026-12-08; a copy is kept).
  * Staff may change orders dated today or yesterday; admins may change any order. Only an admin changes an item's SKU.
  * The invoice no. of a NEED INVOICE purchase may be typed by anyone logged in (staff, accounts, admin).
  * Every changed cell is kept in sheet_edits (who, when, old value, new value). A Save can be undone: the old
    values are put back, checked the same way.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.dashboard import NEED_INV, _n, _order_lines, is_cancelled, party_key

ORDER_TAB, INOUT_TAB = "Order_Log", "In/Out (Manual)1"
# field -> Order_Log column (letter) and the column of the platform's copy (order_log_lines)
ORDER_COLS = {"customer": "D", "po_number": "E", "description": "G", "sku": "H", "part_number": "I", "make": "J",
              "quoted_qty": "K", "qty": "L", "unit_price": "M", "status": "O"}
ORDER_DB = {"customer": "customer", "po_number": "po_number", "description": "description", "sku": "sku",
            "part_number": "part_number", "make": "make", "quoted_qty": "quoted_qty", "qty": "ordered_qty",
            "unit_price": "unit_price", "status": "status"}
NUMBER_FIELDS = {"qty", "quoted_qty", "unit_price", "purchase_price", "purchase_qty", "out_qty", "out_price"}
TEXT_MAX = {"customer": 200, "po_number": 80, "description": 300, "part_number": 80, "make": 80, "sku": 40}
LABELS = {"customer": "Client", "po_number": "PO number", "description": "Description", "sku": "SKU",
          "part_number": "Part no.", "make": "Make", "qty": "Qty", "quoted_qty": "Quoted qty", "unit_price": "Unit price",
          "status": "Status",
          "added": "Item added", "supplier_invoice": "Invoice no.", "purchase_price": "Purchase price", "bom": "BOM",
          "purchase_party": "Party", "purchase_date": "Invoice date", "purchase_sku": "SKU", "purchase_qty": "Qty",
          "out_client": "Client", "out_po": "PO number", "out_invoice": "Our invoice no.", "out_date": "Dispatch date",
          "out_sku": "SKU", "out_qty": "Qty sent", "out_price": "Sale price",
          "deleted": "Row deleted"}
MAX_PRICE = Decimal(100_000_000)
# Why an item / a whole order is cancelled (the user's list, 2026-12-05). "item_removed" is for one item only.
CANCEL_REASONS = {"mistake": "Punched by mistake / punched twice", "client_cancelled": "Client cancelled the PO",
                  "item_removed": "Client removed this item", "rate": "Rate not agreed", "other": "Other"}
ORDER_CANCEL_REASONS = ("mistake", "client_cancelled", "rate", "other")
UNDO_ADDED = "Undo of an item added by mistake"
MAX_QTY = Decimal(1_000_000)
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}T")   # a PO the sheet turned into a date: its shown text can't be checked


class EditError(Exception):
    def __init__(self, message: str, status_code: int = 422, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.extra = extra or {}


# --------------------------------------------------------------------------- small helpers
def _user(user: dict[str, Any] | None) -> dict[str, Any]:
    """The logged-in user. None only when AUTH_REQUIRED=off (automated tests): then an admin."""
    if not user:
        return {"username": "(no login)", "full_name": "", "role": "admin"}
    return {"username": user["username"], "full_name": user.get("full_name") or "", "role": user["role"]}


def _txt(v: Any, n: int) -> str:
    return " ".join(str(v if v is not None else "").split())[:n]


def _fmt(v: Any) -> str:
    """A value as text, for the log and for the check in the sheet (4.000 -> "4", None -> "")."""
    if v is None:
        return ""
    if isinstance(v, Decimal):
        return str(_n(v))
    if isinstance(v, float):
        return str(_n(Decimal(str(v))))
    return str(v)


def _num(v: Any, what: str) -> Decimal:
    try:
        d = Decimal(str(v).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        raise EditError(f"{what} is not a number.") from None
    if not d.is_finite():
        raise EditError(f"{what} is not a number.")
    return d


def _same(old: Any, new: Any) -> bool:
    if isinstance(new, Decimal):
        return old is not None and Decimal(str(old)) == new
    return _txt(old, 1000) == _txt(new, 1000)      # "apco" -> "APCO" is a change


def _rid(v: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(v))
    except (ValueError, TypeError):
        raise EditError("Missing request_id.") from None


def can_edit_order(user: dict[str, Any], order_date: date | None, today: date) -> tuple[bool, str]:
    if user["role"] == "admin":
        return True, ""
    if user["role"] != "staff":
        return False, "Orders are changed by staff and admins."
    if order_date and today - timedelta(days=1) <= order_date <= today:
        return True, ""
    return False, "Staff can change orders punched today or yesterday. Ask an admin to change older orders."


def _sheet_value(field: str, v: Any) -> Any:
    """What is sent to the sheet: a number for Qty / Unit price, text otherwise ("" = blank)."""
    if field in NUMBER_FIELDS:
        return "" if v in (None, "") else float(v)
    return v


# --------------------------------------------------------------------------- the log
def _log(conn, rid: uuid.UUID, user: dict[str, Any], tab: str, row: int, col: str, field: str, ref: str, sku: str,
         old: Any, new: Any, undo_of: int | None = None, note: str = "") -> int:
    return conn.execute(
        """INSERT INTO sheet_edits (username, request_id, tab, sheet_row, col, field, ref, sku, old_value, new_value, undo_of,
                                    note)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (user["username"], rid, tab, row, col, field, ref[:80], sku[:40], _fmt(old)[:500], _fmt(new)[:500], undo_of,
         (note or "")[:500])
    ).fetchone()["id"]


def _reason(reason: Any, note: Any, whole_order: bool = False) -> tuple[str, str]:
    """(label, note) of a cancel, checked: a reason from the list; "Other" needs a note."""
    key = str(reason or "").strip()
    allowed = ORDER_CANCEL_REASONS if whole_order else tuple(CANCEL_REASONS)
    if key not in allowed:
        raise EditError("Choose why it is cancelled: " + ", ".join(CANCEL_REASONS[k] for k in allowed) + ".")
    note = _txt(note, 150)
    if key == "other" and not note:
        raise EditError("Write the reason in the note (you chose Other).")
    return CANCEL_REASONS[key], note


def _cancel_text(u: dict[str, Any], today: date, label: str, note: str) -> str:
    """Order_Log column O: "CANCELLED by ramesh on 05/12/2026 · Client cancelled the PO · note"."""
    why = note if label == "Other" else label + (f" · {note}" if note else "")
    return _txt(f"CANCELLED by {u['username']} on {today:%d/%m/%Y} · {why}", 250)


def _mark(conn, ids: list[int], status: str, reason: str = "") -> None:
    if ids:
        conn.execute("UPDATE sheet_edits SET status = %s, reason = %s WHERE id = ANY(%s)", (status, reason[:1000], ids))
        conn.commit()


def _earlier(conn, rid: uuid.UUID) -> list[dict[str, Any]]:
    """A Save sent again with the same request_id (its answer was lost): what the first try logged."""
    rows = conn.execute("SELECT id, status FROM sheet_edits WHERE request_id = %s", (rid,)).fetchall()
    conn.commit()
    return rows


def _send(conn, ids: list[int], call, no_answer: type[Exception], err: type[Exception]) -> dict[str, Any]:
    """Call the sheet's script and record what happened to these logged cells."""
    try:
        ans = call()
    except no_answer as exc:
        _mark(conn, ids, "unknown", str(exc))
        raise EditError(f"{exc}. It may or may not be saved: press Save again (it can never be saved twice), or "
                        "reopen in 2 minutes to see.", 503, {"code": "no_answer"}) from None
    except err as exc:
        _mark(conn, ids, "failed", str(exc))
        raise EditError(f"Not saved: {exc}", 502) from None
    if ans.get("status") == "changed":
        why = "; ".join(str(m) for m in ans.get("mismatches") or [])
        _mark(conn, ids, "changed", why)
        raise EditError("Nothing was saved: the sheet was changed meanwhile (" + (why[:300] or "rows moved") +
                        "). The latest data was read again: check it and save again.", 409, {"code": "changed"})
    if ans.get("status") != "ok":
        _mark(conn, ids, "failed", f"unexpected answer {ans.get('status')}")
        raise EditError("The sheet gave an unexpected answer; nothing is known to be saved.", 502)
    return ans


# --------------------------------------------------------------------------- Order_Log
def _order_rows(conn, order_number: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM order_log_lines WHERE upper(order_number) = upper(%s) ORDER BY sheet_row",
                        (order_number.strip(),)).fetchall()
    conn.commit()
    if not rows:
        raise EditError(f"Order {order_number} is not in Order_Log (yet).", 404)
    return rows


def _sent(conn, order_number: str) -> dict[int, Decimal]:
    num = order_number.strip().upper()
    return {ln["sheet_row"]: ln["sent"] for ln in _order_lines(conn) if ln["order_number"].upper() == num}


def _products(conn, skus: list[str]) -> dict[str, dict[str, Any]]:
    keys = sorted({s.upper() for s in skus if s})
    if not keys:
        return {}
    rows = conn.execute("""SELECT DISTINCT ON (upper(sku)) upper(sku) AS key, sku, part_number, description, extra
                           FROM products WHERE is_active AND upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC""",
                        (keys,)).fetchall()
    conn.commit()
    return {r["key"]: r for r in rows}


def order_for_edit(conn, order_number: str, user: dict[str, Any] | None, today: date | None = None) -> dict[str, Any]:
    """One punched order as Order_Log has it (the platform's copy), what this user may change, and its edit history."""
    u, today = _user(user), today or date.today()
    rows = _order_rows(conn, order_number)
    sent = _sent(conn, order_number)
    first = rows[0]
    ok, why = can_edit_order(u, first["order_date"], today)
    return {"order_number": first["order_number"], "customer": first["customer"], "po_number": first["po_number"],
            "enquiry_number": first["enquiry_number"],
            "order_date": first["order_date"].isoformat() if first["order_date"] else None,
            "can_edit": ok, "why_not": why, "can_change_sku": u["role"] == "admin",
            "cancel_reasons": [{"key": k, "label": v, "whole_order": k in ORDER_CANCEL_REASONS} for k, v in CANCEL_REASONS.items()],
            "lines": [{"row": r["sheet_row"], "sku": r["sku"], "part_number": r["part_number"],
                       "description": r["description"], "make": r["make"], "qty": _n(r["ordered_qty"]),
                       "unit_price": _n(r["unit_price"]), "status": r["status"], "cancelled": is_cancelled(r),
                       "sent": _n(sent.get(r["sheet_row"], Decimal(0)))} for r in rows],
            "history": history(conn, ref=first["order_number"], limit=200)}


def _plan_order(conn, rows: list[dict[str, Any]], body: dict[str, Any], u: dict[str, Any], today: date,
                get_clients=None):
    """{sheet_row: {field: (old, new)}} and the items to add, after every check. get_clients(): the client list
    (asked only when the client is really changed: a NEW client name must be one of the list, as in Punch Order)."""
    by_row = {r["sheet_row"]: r for r in rows}
    order_number = rows[0]["order_number"]
    changes: dict[int, dict[str, tuple[Any, Any]]] = defaultdict(dict)
    for f in ("customer", "po_number"):            # the same for every row of the order
        if body.get(f) is None:
            continue
        new = _txt(body[f], TEXT_MAX[f])
        if f == "customer" and not new:
            raise EditError("The client name can't be blank.")
        if f == "customer" and get_clients is not None and any(not _same(r[f], new) for r in rows):
            from app.orders import client_key
            known = get_clients()
            hit = next((c for c in known if client_key(c) == client_key(new)), None)
            if hit is None:
                raise EditError(f'"{new}" is not in the client list. Pick a client from the list (a new client is '
                                "added first in Punch Order: ➕ Add as new client).")
            new = hit                               # exactly as written in the list
        for r in rows:
            if not _same(r[f], new):
                changes[r["sheet_row"]][f] = (r[f], new)
    items = body.get("lines") or []
    if len(items) > 300:
        raise EditError("Too many items in one change.")
    sent = _sent(conn, order_number) if items else {}
    new_skus = [str(it.get("sku") or "").strip() for it in items if it.get("sku") is not None]
    add = body.get("add") or []
    prod = _products(conn, new_skus + [str(a.get("sku") or "").strip() for a in add])
    seen: set[int] = set()
    for it in items:
        row = it.get("row")
        r = by_row.get(row) if isinstance(row, int) else None
        if r is None:
            raise EditError(f"Row {row} is not an item of order {order_number}.")
        if row in seen:
            raise EditError(f"Row {row} is twice in this change.")
        seen.add(row)
        label = f"{r['sku']} (row {row})"
        done = sent.get(row, Decimal(0))
        cancelled = is_cancelled(r)
        mine: dict[str, tuple[Any, Any]] = {}
        for f in ("sku", "part_number", "description", "make", "qty", "unit_price"):
            if it.get(f) is None:
                continue
            if f in NUMBER_FIELDS:
                new = _num(it[f], f"{label}: {LABELS[f]}")
                if f == "qty" and not (0 < new <= MAX_QTY):
                    raise EditError(f"{label}: the quantity must be more than 0. To remove the item, cancel it.")
                if f == "qty" and new < done:
                    raise EditError(f"{label}: {_n(done)} were already sent, the quantity can't be less than that.")
                if f == "unit_price" and not (0 <= new <= Decimal(100_000_000)):
                    raise EditError(f"{label}: the unit price must be 0 or more.")
                old = r[ORDER_DB[f]]
            else:
                new = _txt(it[f], TEXT_MAX[f])
                old = r[f]
                if f == "sku":
                    new = new.upper()
                    if not new:
                        raise EditError(f"{label}: the SKU can't be blank.")
            if _same(old, new):
                continue
            if f == "sku":
                if u["role"] != "admin":
                    raise EditError("Only an admin can change an item's SKU.", 403)
                if new not in prod:
                    raise EditError(f"{new} is not in the ITEM LIST (or not active): use a real SKU.")
                if done > 0:
                    raise EditError(f"{label}: {_n(done)} were already sent with this SKU; it can't be changed now.")
            mine[f] = (old, new)
        # Column K "quoted qty" follows the new qty when it was the same as the old one (as punched: K = L). A different
        # K is a real quoted-vs-ordered difference and stays as it is. Unknown K (copy not read yet): not touched.
        if "qty" in mine and r.get("quoted_qty") is not None and _same(r["quoted_qty"], mine["qty"][0]):
            mine["quoted_qty"] = (r["quoted_qty"], mine["qty"][1])
        if "sku" in mine:   # the new SKU's part no. / description / make from the ITEM LIST, unless typed
            p = prod[mine["sku"][1]]
            for f, v in (("part_number", p["part_number"]), ("description", p["description"]),
                         ("make", (p["extra"] or {}).get("MAKE", ""))):
                if f not in mine and it.get(f) is None and v and not _same(r[f], v):
                    mine[f] = (r[f], _txt(v, TEXT_MAX[f]))
        want = it.get("cancel")
        if want is True and not cancelled:
            if done > 0:
                raise EditError(f"{label}: {_n(done)} were already sent. Change the quantity to {_n(done)} instead of "
                                "cancelling.")
            if mine:
                raise EditError(f"{label}: cancel the item or change it, not both at once.")
            label, why = _reason(it.get("cancel_reason"), it.get("cancel_note"))
            mine["status"] = (r["status"], _cancel_text(u, today, label, why))
        elif want is False and cancelled:
            mine["status"] = (r["status"], "")
        elif cancelled and mine:
            raise EditError(f"{label} is cancelled: open it again first (untick Cancel), then change it.")
        changes[row].update(mine)
    adds = []
    for i, a in enumerate(add, 1):
        sku = str(a.get("sku") or "").strip().upper()
        if not sku:
            raise EditError(f"New item {i}: choose a SKU.")
        p = prod.get(sku)
        if p is None:
            raise EditError(f"New item {i}: {sku} is not in the ITEM LIST (or not active).")
        qty = _num(a.get("qty"), f"New item {sku}: Qty")
        price = _num(a.get("unit_price") if a.get("unit_price") not in (None, "") else 0, f"New item {sku}: Unit price")
        if not (0 < qty <= MAX_QTY):
            raise EditError(f"New item {sku}: the quantity must be more than 0.")
        if price < 0:
            raise EditError(f"New item {sku}: the unit price must be 0 or more.")
        ex = p["extra"] or {}
        adds.append({"sku": p["sku"], "part_no": _txt(a.get("part_number"), 80) or p["part_number"] or "",
                     "description": _txt(a.get("description"), 300) or p["description"] or "",
                     "make": _txt(a.get("make"), 80) or ex.get("MAKE", ""),
                     "quoted_qty": float(qty), "received_qty": float(qty), "unit_price": float(price)})
    if len(adds) > 200:
        raise EditError("Too many new items (max 200).")
    return {k: v for k, v in changes.items() if v}, adds


def _plan_cancel_order(conn, rows: list[dict[str, Any]], body: dict[str, Any], u: dict[str, Any], today: date
                       ) -> tuple[dict[int, dict[str, tuple[Any, Any]]], dict[str, list[str]]]:
    """Cancel a whole order (the user's decision 2026-12-05): every item not sent yet is cancelled; an item partly sent
    keeps what was sent (its qty becomes the sent qty); an item fully sent stays. Nothing is deleted."""
    c = body.get("cancel_order") or {}
    if body.get("lines") or body.get("add") or body.get("customer") is not None or body.get("po_number") is not None:
        raise EditError("Cancel the whole order on its own: save other changes first, or not at all.")
    label, why = _reason(c.get("reason"), c.get("note"), whole_order=True)
    status = _cancel_text(u, today, label, why)
    sent = _sent(conn, rows[0]["order_number"])
    changes: dict[int, dict[str, tuple[Any, Any]]] = {}
    told: dict[str, list[str]] = {"cancelled": [], "reduced": [], "kept": []}
    for r in rows:
        if is_cancelled(r):
            continue
        done, qty = sent.get(r["sheet_row"], Decimal(0)), r["ordered_qty"] or Decimal(0)
        if done <= 0:
            changes[r["sheet_row"]] = {"status": (r["status"], status)}
            told["cancelled"].append(r["sku"])
        elif done < qty:     # what was sent stays; the rest is no longer to send
            ch = {"qty": (qty, done)}
            if r.get("quoted_qty") is not None and _same(r["quoted_qty"], qty):
                ch["quoted_qty"] = (r["quoted_qty"], done)
            changes[r["sheet_row"]] = ch
            told["reduced"].append(f"{r['sku']} ({_n(done)} of {_n(qty)} sent)")
        else:
            told["kept"].append(r["sku"])
    if not changes:
        raise EditError("Nothing left to cancel: every item of this order was already sent or cancelled.")
    return changes, told


def _needs_note(changes: dict[int, dict[str, tuple[Any, Any]]]) -> str:
    """What a Save must explain in its note: a rate going down, or an SKU changed ('' = no note needed)."""
    why = set()
    for ch in changes.values():
        if "sku" in ch:
            why.add("the SKU changes")
        if "unit_price" in ch:
            old, new = ch["unit_price"]
            if old is not None and new is not None and Decimal(str(new)) < Decimal(str(old)):
                why.add("a rate goes down")
    return " and ".join(sorted(why))


def edit_order(conn, sheet, order_number: str, body: dict[str, Any], user: dict[str, Any] | None,
               today: date | None = None) -> dict[str, Any]:
    """Save changes to a punched order in Order_Log (sheet = app.order_sheet.OrderSheet).
    body: {request_id, customer?, po_number?, lines: [{row, sku?, part_number?, description?, make?, qty?, unit_price?,
    cancel?}], add: [{sku, qty, unit_price, part_number?, description?, make?}]}; only what differs is written."""
    from app.order_sheet import OrderSheetError, OrderSheetNoAnswer
    u, today = _user(user), today or date.today()
    rid = _rid(body.get("request_id"))
    rows = _order_rows(conn, order_number)
    first = rows[0]
    ok, why = can_edit_order(u, first["order_date"], today)
    if not ok:
        raise EditError(why, 403)
    # The same Save sent again (its answer was lost): the part already written is not sent again. The changed cells
    # and the added items are two requests to the sheet (request_id, and one derived from it for the items).
    arid = uuid.uuid5(rid, "add")
    earlier, earlier_add = _earlier(conn, rid), _earlier(conn, arid)
    edit_done = any(e["status"] == "written" for e in earlier)
    add_done = any(e["status"] == "written" for e in earlier_add)
    if edit_done and (add_done or not body.get("add")):
        return {"status": "ok", "cells": 0, "added": 0, "already": True}
    def get_clients() -> list[str]:
        from app.orders import client_names
        try:
            return client_names(sheet)["clients"]
        except OrderSheetError as exc:
            raise EditError(f"The client list could not be read, so the client was not changed: {exc}", 503) from None
    told = None
    if body.get("cancel_order"):
        changes, told = _plan_cancel_order(conn, rows, body, u, today)
        adds = []
    else:
        changes, adds = _plan_order(conn, rows, body, u, today, get_clients if hasattr(sheet, "clients") else None)
    note = _txt(body.get("note"), 300)
    need = _needs_note(changes)
    if need and not note and not edit_done:
        raise EditError(f"Write why in the Note box: {need}.")
    if told is not None:     # the cancel reason is the note of every cell of this Save
        c = body["cancel_order"]
        label, why = _reason(c.get("reason"), c.get("note"), whole_order=True)
        note = f"Whole order cancelled: {label}" + (f" · {why}" if why else "")
    if edit_done:
        changes = {}
    if add_done:
        adds = []
    unsure = [e["id"] for e in earlier if e["status"] in ("pending", "unknown")]
    if not changes and unsure:   # the first try was written after all: the sheet (read again since) has the new values
        _mark(conn, unsure, "written", "seen in the sheet after a lost answer")
    if not changes and not adds:
        if unsure:
            return {"status": "ok", "cells": 0, "added": 0, "already": True}
        raise EditError("Nothing changed.")
    if changes:
        _mark(conn, unsure, "failed", "sent again")
    if adds:
        _mark(conn, [e["id"] for e in earlier_add if e["status"] in ("pending", "unknown")], "failed", "sent again")
    by_row = {r["sheet_row"]: r for r in rows}
    out = {"status": "ok", "cells": 0, "added": 0}
    if changes:
        payload, ids = [], []
        with conn.transaction():
            for row, ch in sorted(changes.items()):
                r = by_row[row]
                expect: dict[str, Any] = {"B": r["order_number"], "H": r["sku"]}
                sets: dict[str, Any] = {}
                for f, (old, new) in ch.items():
                    c = ORDER_COLS[f]
                    if not (f == "po_number" and ISO_DATE.match(str(old or ""))):
                        expect[c] = _fmt(old)
                    sets[c] = _sheet_value(f, new)
                    ids.append(_log(conn, rid, u, ORDER_TAB, row, c, f, r["order_number"], r["sku"], old, new,
                                    note=_cell_note(f, new, note)))
                payload.append({"row": row, "expect": expect, "set": sets})
        ans = _send(conn, ids, lambda: sheet.edit(str(rid), payload), OrderSheetNoAnswer, OrderSheetError)
        _mark(conn, ids, "written")
        with conn.transaction():     # the copy shows it right away (the next sheet read replaces it anyway)
            for row, ch in changes.items():
                for f, (_old, new) in ch.items():
                    conn.execute(f"UPDATE order_log_lines SET {ORDER_DB[f]} = %s WHERE sheet_row = %s",
                                 (None if new == "" and f in NUMBER_FIELDS else new, row))
        out["cells"] = ans.get("cells", len(ids))
    if adds:
        with conn.transaction():
            ids = [_log(conn, arid, u, ORDER_TAB, 0, "", "added", first["order_number"], a["sku"], "",
                        f"{a['sku']} x {_fmt(Decimal(str(a['received_qty'])))} @ {_fmt(Decimal(str(a['unit_price'])))}",
                        note=note)
                   for a in adds]
        try:
            ans = _send(conn, ids, lambda: sheet.add_items(str(arid), first["order_number"], first["sheet_row"], adds),
                        OrderSheetNoAnswer, OrderSheetError)
        except EditError as exc:
            if out["cells"]:
                raise EditError(f"The changes were saved, but the new items were NOT added: {exc}", exc.status_code,
                                exc.extra) from None
            raise
        top = int(ans["first_row"])
        with conn.transaction():
            for i, (a, eid) in enumerate(zip(adds, ids)):
                conn.execute("UPDATE sheet_edits SET status = 'written', sheet_row = %s WHERE id = %s", (top + i, eid))
                conn.execute(
                    """INSERT INTO order_log_lines (sheet_row, order_number, order_date, customer, po_number, sku, part_number,
                                                    description, make, ordered_qty, unit_price, enquiry_number, status,
                                                    quoted_qty)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '', %s) ON CONFLICT (sheet_row) DO NOTHING""",
                    (top + i, first["order_number"], first["order_date"], first["customer"], first["po_number"],
                     a["sku"].upper(), a["part_no"], a["description"], a["make"], Decimal(str(a["received_qty"])),
                     Decimal(str(a["unit_price"])), first["enquiry_number"], Decimal(str(a["quoted_qty"]))))
        out["added"] = len(adds)
    if told is not None:
        out["cancel_order"] = told
    return out


def _cell_note(field: str, new: Any, note: str) -> str:
    """A cancelled item's reason is in its own status text; other cells carry the Save's note."""
    if field == "status" and str(new or "").upper().startswith("CANCELLED") and " · " in str(new):
        return note if note.startswith("Whole order cancelled") else "Cancelled: " + str(new).split(" · ", 1)[1]
    return note


# --------------------------------------------------------------------------- In/Out: invoice no. of a NEED INVOICE purchase
def fill_invoice(conn, sheet, body: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    """Type the supplier's invoice no. (column J) on the In rows of one purchase saved as NEED INVOICE / blank.
    body: {request_id, rows: [sheet rows], invoice_no, confirm_duplicate}. sheet = LocalPurchaseSheet."""
    from app.local_purchase_sheet import LocalPurchaseSheetError, LocalPurchaseSheetNoAnswer
    u = _user(user)
    rid = _rid(body.get("request_id"))
    inv = _txt(body.get("invoice_no"), 60)
    if not inv or NEED_INV.match(inv):
        raise EditError("Type the invoice number from the supplier's bill.")
    want = sorted({int(r) for r in body.get("rows") or [] if isinstance(r, int)})
    if not want or len(want) > 300:
        raise EditError("Choose the purchase (its rows).")
    if any(e["status"] == "written" for e in _earlier(conn, rid)):
        return {"status": "ok", "rows": 0, "already": True}
    moves = {m["sheet_row"]: m for m in conn.execute(
        """SELECT sheet_row, sku, direction, party, ref, invoice_no, move_date, date_text FROM stock_moves
           WHERE source = 'manual' AND sheet_row = ANY(%s)""", (want,)).fetchall()}
    conn.commit()
    for row in want:
        m = moves.get(row)
        if m is None or m["direction"] != "In" or not m["party"]:
            raise EditError(f"Row {row} of In/Out is not a purchase (In row with a party).")
        if (m["invoice_no"] or "").strip() or ((m["ref"] or "").strip() and not NEED_INV.match(m["ref"])):
            raise EditError(f"Row {row} ({m['sku']}) already has an invoice no. ({m['ref'] or m['invoice_no']}).", 409,
                            {"code": "changed"})
    if len({party_key(m["party"]) for m in moves.values()}) > 1 or len({m["move_date"] or m["date_text"] for m in moves.values()}) > 1:
        raise EditError("These rows are not one purchase (different party or date).")
    party = next(iter(moves.values()))["party"]
    if not body.get("confirm_duplicate"):
        dup = [r["sheet_row"] for r in conn.execute(
            """SELECT sheet_row, party FROM stock_moves WHERE source = 'manual' AND direction = 'In'
               AND upper(trim(ref)) = upper(%s)""", (inv,)).fetchall() if party_key(r["party"]) == party_key(party)]
        conn.commit()
        if dup:
            raise EditError(f"Invoice {inv} of {party} is already in In/Out (row {dup[0]}). Is this the same bill? "
                            "Save again to type it anyway.", 409, {"code": "duplicate_invoice", "rows": dup[:10]})
    payload, ids = [], []
    with conn.transaction():
        for row in want:
            m = moves[row]
            payload.append({"row": row, "expect": {"B": m["sku"], "J": m["ref"] or "", "K": m["party"], "L": ""},
                            "set": {"J": inv}})
            ids.append(_log(conn, rid, u, INOUT_TAB, row, "J", "supplier_invoice", party, m["sku"], m["ref"] or "", inv))
    _send(conn, ids, lambda: sheet.edit(str(rid), INOUT_TAB, payload), LocalPurchaseSheetNoAnswer, LocalPurchaseSheetError)
    _mark(conn, ids, "written")
    conn.execute("UPDATE stock_moves SET ref = %s WHERE source = 'manual' AND sheet_row = ANY(%s)", (inv, want))
    conn.commit()
    return {"status": "ok", "rows": len(want)}


# --------------------------------------------------------------------------- In/Out: the price of a purchase saved at ₹0
def fill_price(conn, sheet, body: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    """Type the Unit Price (column N) of In rows of one purchase that were saved with price 0 / blank (the price was not
    known when it was punched). body: {request_id, prices: [{row, unit_price}]}. Only rows still at 0 / blank are
    changed; a row that has a price already is refused (nothing is written). sheet = LocalPurchaseSheet."""
    from app.dashboard import not_a_supplier
    from app.local_purchase_sheet import LocalPurchaseSheetError, LocalPurchaseSheetNoAnswer
    u = _user(user)
    rid = _rid(body.get("request_id"))
    want: dict[int, Decimal] = {}
    for p in body.get("prices") or []:
        row = p.get("row") if isinstance(p, dict) else None
        if not isinstance(row, int):
            raise EditError("Choose the purchase (its rows).")
        price = _num(p.get("unit_price"), f"Row {row}: price")
        if not (0 < price <= MAX_PRICE):
            raise EditError(f"Row {row}: the price must be more than 0.")
        if row in want:
            raise EditError(f"Row {row} is given twice.")
        want[row] = price
    if not want or len(want) > 300:
        raise EditError("Type at least one price.")
    if any(e["status"] == "written" for e in _earlier(conn, rid)):
        return {"status": "ok", "rows": 0, "already": True}
    moves = {m["sheet_row"]: m for m in conn.execute(
        """SELECT sheet_row, sku, direction, party, ref, invoice_no, unit_price, move_date, date_text FROM stock_moves
           WHERE source = 'manual' AND sheet_row = ANY(%s)""", (list(want),)).fetchall()}
    conn.commit()
    for row in want:
        m = moves.get(row)
        if (m is None or m["direction"] != "In" or not m["party"] or not_a_supplier(m["party"], m["ref"])
                or re.match(r"\s*RETURN", m["ref"] or "", re.I)):   # the same rule as the Local purchases list
            raise EditError(f"Row {row} of In/Out is not a purchase (In row with a supplier).")
        if m["unit_price"]:
            raise EditError(f"Row {row} ({m['sku']}) already has a price ({_fmt(m['unit_price'])}). Nothing was saved.", 409,
                            {"code": "changed"})
    if len({party_key(m["party"]) for m in moves.values()}) > 1 or len({m["move_date"] or m["date_text"] for m in moves.values()}) > 1:
        raise EditError("These rows are not one purchase (different party or date).")
    party = next(iter(moves.values()))["party"]
    payload, ids = [], []
    with conn.transaction():
        for row, price in sorted(want.items()):
            m = moves[row]
            old = "" if m["unit_price"] is None else _fmt(m["unit_price"])
            payload.append({"row": row, "expect": {"B": m["sku"], "K": m["party"], "N": old}, "set": {"N": float(price)}})
            ids.append(_log(conn, rid, u, INOUT_TAB, row, "N", "purchase_price", party, m["sku"], old, price))
    _send(conn, ids, lambda: sheet.edit(str(rid), INOUT_TAB, payload), LocalPurchaseSheetNoAnswer, LocalPurchaseSheetError)
    _mark(conn, ids, "written")
    with conn.transaction():
        for row, price in want.items():
            conn.execute("UPDATE stock_moves SET unit_price = %s WHERE source = 'manual' AND sheet_row = %s", (price, row))
    return {"status": "ok", "rows": len(want)}


# --------------------------------------------------------------------------- history and undo
def history(conn, q: str = "", ref: str = "", tab: str = "", limit: int = 300) -> list[dict[str, Any]]:
    """Who changed what, the newest first. Saves that were not written are listed too (with why)."""
    where, args = ["true"], []
    if ref:
        where.append("upper(e.ref) = upper(%s)")
        args.append(ref)
    if tab == "BOM":                       # the BOM sheet: its Raw, FG and Raw Material tabs
        where.append("e.tab LIKE 'BOM %%'")
    elif tab:
        where.append("e.tab = %s")
        args.append(tab)
    for w in (q or "").split()[:5]:
        where.append("(e.ref ILIKE %s OR e.sku ILIKE %s OR e.username ILIKE %s OR e.old_value ILIKE %s OR e.new_value ILIKE %s)")
        args += [f"%{w}%"] * 5
    rows = conn.execute(
        f"""SELECT e.*, u.full_name FROM sheet_edits e LEFT JOIN users u ON u.username = e.username
            WHERE {' AND '.join(where)} ORDER BY e.id DESC LIMIT %s""", (*args, max(1, min(limit, 2000)))).fetchall()
    conn.commit()
    return [{"id": r["id"], "at": r["at"].astimezone().isoformat(), "username": r["username"],
             "full_name": r["full_name"] or "", "request_id": str(r["request_id"]), "tab": r["tab"], "row": r["sheet_row"],
             "col": r["col"], "field": r["field"], "label": LABELS.get(r["field"], r["field"]), "ref": r["ref"],
             "sku": r["sku"], "old": r["old_value"], "new": r["new_value"], "status": r["status"], "reason": r["reason"],
             "undo_of": r["undo_of"], "undone_by": r["undone_by"], "note": r.get("note") or "",
             "can_undo": r["status"] == "written" and r["undone_by"] is None and r["undo_of"] is None
                         and (r["col"] != "" or (r["field"] == "added" and r["sheet_row"] > 0))} for r in rows]


def _k_follows_undo(conn, row: int, cs: list[dict[str, Any]]) -> tuple[str, str] | None:
    """Undoing a qty change: column K (quoted qty) goes back too when it now equals the qty being undone and the Save
    did not change K itself (e.g. a Save from before K was copied, after which K was typed to match). (old, new)."""
    q = next((c for c in cs if c["field"] == "qty"), None)
    if q is None or any(c["field"] == "quoted_qty" for c in cs) or q["new_value"] in ("", None):
        return None
    cur = conn.execute("SELECT quoted_qty FROM order_log_lines WHERE sheet_row = %s", (row,)).fetchone()
    if not cur or cur["quoted_qty"] is None or not _same(cur["quoted_qty"], Decimal(q["new_value"])):
        return None
    return _fmt(cur["quoted_qty"]), q["old_value"]


def undo(conn, request_id: str, user: dict[str, Any] | None, get_order_sheet, get_inout_sheet,
         today: date | None = None) -> dict[str, Any]:
    """Put back the old values of one Save (every cell it wrote, not yet undone). Checked like any edit: a cell that
    was changed again since then is not touched (nothing is written). Added items can't be removed: cancel them."""
    from app.local_purchase_sheet import LocalPurchaseSheetError, LocalPurchaseSheetNoAnswer
    from app.order_sheet import OrderSheetError, OrderSheetNoAnswer
    u, today = _user(user), today or date.today()
    src = _rid(request_id)
    cells = conn.execute("""SELECT * FROM sheet_edits WHERE request_id = %s AND status = 'written' AND undone_by IS NULL
                            AND (col <> '' OR (field = 'added' AND sheet_row > 0)) ORDER BY id""", (src,)).fetchall()
    conn.commit()
    if not cells:
        raise EditError("Nothing to undo in this change.")
    tab = cells[0]["tab"]
    if u["role"] != "admin":
        if any(c["username"] != u["username"] for c in cells):
            raise EditError("Only an admin can undo someone else's change.", 403)
        if tab == ORDER_TAB:
            ok, why = can_edit_order(u, _order_rows(conn, cells[0]["ref"])[0]["order_date"], today)
            if not ok:
                raise EditError(why, 403)
    if tab.startswith("BOM "):
        return _undo_bom(conn, cells, u, src)
    if tab == INOUT_TAB and any(c["field"] in ("purchase_party", "purchase_date", "purchase_sku", "purchase_qty")
                                for c in cells):
        from app.purchase_edit import _tally, _tally_error   # entered in Tally since: not changed (the user's rule)
        t = _tally(conn, sorted({c["sheet_row"] for c in cells}))
        if t:
            raise _tally_error(t)
    if tab == INOUT_TAB and any(c["field"].startswith("out_") for c in cells):
        from app import dispatch_edit                       # a dispatch entered in Tally since: not changed either
        t = dispatch_edit._tally(conn, sorted({c["sheet_row"] for c in cells}))
        if t:
            raise dispatch_edit._tally_error(t)
    rid = uuid.uuid4()
    by_row: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for c in cells:
        by_row[c["sheet_row"]].append(c)
    payload, ids, back = [], [], []
    k_ids, k_back = [], []      # column K brought back with the qty (not a cell of the undone Save)
    with conn.transaction():
        for row, cs in sorted(by_row.items()):
            if tab == ORDER_TAB and cs[0]["field"] == "added":
                # an added item is never deleted: Undo cancels its row (it must still be as added: not cancelled)
                c = cs[0]
                new = f"CANCELLED by {u['username']} on {today:%d/%m/%Y} · {UNDO_ADDED}"
                payload.append({"row": row, "expect": {"B": c["ref"], "H": c["sku"], "O": ""}, "set": {"O": new}})
                ids.append(_log(conn, rid, u, tab, row, "O", "status", c["ref"], c["sku"], "", new, undo_of=c["id"],
                                note=UNDO_ADDED))
                back.append(c)
                continue
            if tab == ORDER_TAB:
                sku_now = next((c["new_value"] for c in cs if c["field"] == "sku"), cs[0]["sku"])
                expect: dict[str, Any] = {"B": cs[0]["ref"], "H": sku_now}
            else:
                expect = {"B": cs[0]["sku"]}
            sets: dict[str, Any] = {}
            for c in cs:
                expect[c["col"]] = c["new_value"]
                sets[c["col"]] = _sheet_value(c["field"], c["old_value"])
                ids.append(_log(conn, rid, u, tab, row, c["col"], c["field"], c["ref"], c["sku"], c["new_value"],
                                c["old_value"], undo_of=c["id"]))
                back.append(c)
            k = _k_follows_undo(conn, row, cs) if tab == ORDER_TAB else None
            if k:
                expect["K"], sets["K"] = k[0], _sheet_value("quoted_qty", k[1])
                k_ids.append(_log(conn, rid, u, tab, row, "K", "quoted_qty", cs[0]["ref"], sku_now, k[0], k[1]))
                k_back.append((row, k[1]))
            payload.append({"row": row, "expect": expect, "set": sets})
    ids_back = ids
    ids = ids + k_ids
    if tab == ORDER_TAB:
        sheet = get_order_sheet()
        _send(conn, ids, lambda: sheet.edit(str(rid), payload), OrderSheetNoAnswer, OrderSheetError)
    else:
        sheet = get_inout_sheet()
        _send(conn, ids, lambda: sheet.edit(str(rid), tab, payload), LocalPurchaseSheetNoAnswer, LocalPurchaseSheetError)
    _mark(conn, ids, "written")
    with conn.transaction():
        for row, v in k_back:
            conn.execute("UPDATE order_log_lines SET quoted_qty = %s WHERE sheet_row = %s",
                         (Decimal(v) if v not in ("", None) else None, row))
        for c, new_id in zip(back, ids_back):
            conn.execute("UPDATE sheet_edits SET undone_by = %s WHERE id = %s", (new_id, c["id"]))
            if tab == ORDER_TAB and c["field"] == "added":
                conn.execute("UPDATE order_log_lines SET status = %s WHERE sheet_row = %s",
                             (f"CANCELLED by {u['username']} on {today:%d/%m/%Y} · {UNDO_ADDED}", c["sheet_row"]))
            elif tab == ORDER_TAB:
                f = c["field"]
                v: Any = c["old_value"]
                if f in NUMBER_FIELDS:
                    v = Decimal(v) if v not in ("", None) else None
                elif f == "sku":
                    v = v.upper()
                conn.execute(f"UPDATE order_log_lines SET {ORDER_DB[f]} = %s WHERE sheet_row = %s", (v, c["sheet_row"]))
            elif c["field"] == "purchase_price":
                conn.execute("UPDATE stock_moves SET unit_price = %s WHERE source = 'manual' AND sheet_row = %s",
                             (Decimal(c["old_value"]) if c["old_value"] not in ("", None) else None, c["sheet_row"]))
            elif c["field"] in ("purchase_qty", "purchase_party", "purchase_sku", "purchase_date"):
                # Edit purchase (app/purchase_edit.py): the copy follows (the next read of In/Out confirms it)
                from app.purchase_edit import parse_date_text
                old = c["old_value"] or ""
                if c["field"] == "purchase_qty":
                    sql, args = "qty = %s, qty_text = %s", (Decimal(old) if old else None, old)
                elif c["field"] == "purchase_party":
                    sql, args = "party = %s", (old,)
                elif c["field"] == "purchase_sku":
                    sql, args = "sku = %s", (old.upper(),)
                else:
                    sql, args = "move_date = %s, date_text = %s", (parse_date_text(old), old)
                conn.execute(f"UPDATE stock_moves SET {sql} WHERE source = 'manual' AND sheet_row = %s",
                             (*args, c["sheet_row"]))
            elif c["field"].startswith("out_"):
                # Edit dispatch (app/dispatch_edit.py): the copy follows (the next read of In/Out confirms it)
                from app.purchase_edit import parse_date_text
                old = c["old_value"] or ""
                f = c["field"]
                if f == "out_qty":
                    sql, args = "qty = %s, qty_text = %s", (Decimal(old) if old else None, old)
                elif f == "out_price":
                    sql, args = "unit_price = %s", (Decimal(old) if old else None,)
                elif f in ("out_client", "out_po", "out_invoice"):
                    sql, args = f"{ {'out_client': 'party', 'out_po': 'ref', 'out_invoice': 'invoice_no'}[f]} = %s", (old,)
                elif f == "out_sku":
                    sql, args = "sku = %s", (old.upper(),)
                else:
                    sql, args = "move_date = %s, date_text = %s", (parse_date_text(old), old)
                conn.execute(f"UPDATE stock_moves SET {sql} WHERE source = 'manual' AND sheet_row = %s",
                             (*args, c["sheet_row"]))
            elif c["field"] == "supplier_invoice" and c["col"] == "L":
                conn.execute("UPDATE stock_moves SET invoice_no = %s WHERE source = 'manual' AND sheet_row = %s",
                             (c["old_value"], c["sheet_row"]))
            else:
                conn.execute("UPDATE stock_moves SET ref = %s WHERE source = 'manual' AND sheet_row = %s",
                             (c["old_value"], c["sheet_row"]))
        if tab == INOUT_TAB and any(c["field"].startswith("out_") for c in back):
            _picklists_follow_undo(conn, [c for c in back if c["field"].startswith("out_")])
    return {"status": "ok", "cells": len(ids), "tab": tab}


def _picklists_follow_undo(conn, cells: list[dict[str, Any]]) -> None:
    """A dispatch change undone: the saved picklist goes back too (its WhatsApp again and the live links)."""
    from app.dispatch_edit import _picklists_follow_edit
    from app.purchase_edit import parse_date_text
    rows = sorted({c["sheet_row"] for c in cells})
    had = {c["sheet_row"]: c["new_value"] for c in cells if c["field"] == "out_sku"}
    old = {c["field"]: c["old_value"] for c in cells}
    new = {m["sheet_row"]: {"sku": m["sku"], "qty": m["qty"], "price": m["unit_price"],
                            "old_sku": had.get(m["sheet_row"], m["sku"])}
           for m in conn.execute("SELECT * FROM stock_moves WHERE source = 'manual' AND sheet_row = ANY(%s)", (rows,)).fetchall()
           if m["qty"] is not None}
    _picklists_follow_edit(conn, new, old.get("out_client") or None, old.get("out_po") or None, parse_date_text(old.get("out_date") or ""))


def _undo_bom(conn, cells: list[dict[str, Any]], u: dict[str, Any], src: uuid.UUID) -> dict[str, Any]:
    """Undo a BOM written by the platform (BomApi.gs "edit"): each cell must still show what was written; the old
    contents (a formula as its formula) go back. The BOM change is then no longer in the sheet."""
    from app import bom, bom_change
    from app.bom_sheet import BomSheetError, BomSheetNoAnswer, BomSheetNotConfigured, get_bom_sheet
    if any(c["undo_of"] for c in cells):
        raise EditError("This was already an Undo of a BOM. To put that BOM back, make it again (＋ New BOM on the BOM page).")
    try:
        sheet = get_bom_sheet()
    except BomSheetNotConfigured as exc:
        raise EditError(str(exc), 503) from None
    rid = uuid.uuid4()
    payload, ids = [], []
    with conn.transaction():
        for c in cells:
            payload.append({"tab": c["tab"][4:], "row": c["sheet_row"], "col": c["col"], "expect": c["new_value"],
                            "set": c["old_value"]})
            ids.append(_log(conn, rid, u, c["tab"], c["sheet_row"], c["col"], c["field"], c["ref"], c["sku"],
                            c["new_value"], c["old_value"], undo_of=c["id"]))
    conn.commit()
    _send(conn, ids, lambda: sheet.edit(str(rid), payload), BomSheetNoAnswer, BomSheetError)
    _mark(conn, ids, "written")
    with conn.transaction():
        for c, new_id in zip(cells, ids):
            conn.execute("UPDATE sheet_edits SET undone_by = %s WHERE id = %s", (new_id, c["id"]))
        bom_change.undone(conn, src, u["username"])
    conn.commit()
    try:   # the BOM list as the sheet has it now (the old BOM back for Make kit)
        bom.read_from_sheet(conn, sheet, u["username"])
    except Exception:
        conn.rollback()
    return {"status": "ok", "cells": len(ids), "tab": "BOM"}
