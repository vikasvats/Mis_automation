"""Edit / Delete a dispatch (the user's decisions of 2026-12-09, Picklist tab → Dispatches).

A dispatch = the Out rows of In/Out (Manual)1 for one client, one PO (column J), one invoice no. (L) and one date: the
Accounts page's own sale grouping. Saved from the platform's Picklist OR typed with the sheet's SAVE PICKLIST button:
all of them are listed. Kits (BOM), returns / replacements (RETURN- / REPLACE-) and internal rows (stock correction,
transfers ...) are not dispatches and are never changed here.

The user's answers:
  * Edit every field: client (K), PO (J), invoice no. (L) and date (D) of the whole dispatch; per item the SKU (B),
    the qty (E) and the unit price (N);
  * Delete one item (or several) or the whole dispatch: the rows really go from In/Out (a copy of each is kept);
  * any staff (and admins), any date;
  * a sale marked "entered in Tally" on the Accounts page can't be changed: Undo it there first (Tally too);
  * stock that goes below 0 (a higher qty / another SKU) is shown in red, but allowed.

How (the same safety as Edit / Delete purchase):
  * The page sends back what it showed. Anything different now: nothing is written, look again.
  * Edit goes through the Local Purchase form's script (LocalPurchaseApi.gs "edit", which checks every row first,
    column C = Out too); Delete through the PICKLIST sheet's script (PicklistApi.gs "delete_rows": Out rows only, every
    row checked first, bottom-up, never twice). Both are live already (no new deployment needed).
  * An item of an order with a return or a replacement: only its price and the invoice no. can change (the return /
    replacement counts on the qty that was sent).
  * Every changed cell is kept in Edit history (Undo is there for edits); every deleted row is copied whole to
    deleted_rows; the platform's picklists follow (their items' SKU / qty / price; deleted items go).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from app.dashboard import DashboardError, RETURN_OR_REPLACE_REF, _n, base_sku, not_a_supplier, party_key
from app.purchase_edit import _dec, _products, _q, _stock, parse_date_text
from app.sheet_edit import (INOUT_TAB, ISO_DATE, MAX_PRICE, MAX_QTY, EditError, _earlier, _fmt, _log, _mark, _num,
                            _rid, _send, _txt, _user)

ROLES = ("admin", "staff")
MAX_ROWS = 200
LIST_LIMIT = 150
DELETE_REASONS = {"twice": "Entered twice", "mistake": "Entered by mistake (wrong client / items)",
                  "not_sent": "The goods did not go", "other": "Other"}
NOTE = "Dispatch"           # every edit / delete note starts with it (Edit history tells dispatches apart)
FIELDS = {"B": "out_sku", "D": "out_date", "E": "out_qty", "J": "out_po", "K": "out_client", "L": "out_invoice",
          "N": "out_price"}


# --------------------------------------------------------------------------- what a dispatch is
def is_dispatch(m: dict[str, Any]) -> bool:
    """An Out row to a client: qty above 0, a client in K, not a kit / return / replacement / internal row."""
    return (m["direction"] == "Out" and bool((m["party"] or "").strip()) and m["qty"] is not None and m["qty"] > 0
            and not not_a_supplier(m["party"], m["ref"]) and not RETURN_OR_REPLACE_REF.match(m["ref"] or ""))


def _w(v: Any) -> str:
    return re.sub(r"\W", "", str(v or "")).upper()


def gkey(m: dict[str, Any]) -> tuple:
    """The Accounts page's sale grouping: date + client + PO + invoice no."""
    return (m["move_date"].isoformat() if m["move_date"] else m["date_text"], party_key(m["party"]), _w(m["ref"]),
            _w(m["invoice_no"]))


def _check_role(u: dict[str, Any]) -> None:
    if u["role"] not in ROLES:
        raise EditError("Dispatches are changed by staff and admins.", 403)


def _po2order(conn) -> dict[str, str]:
    out: dict[str, str] = {}
    for r in conn.execute("""SELECT order_number, po_number FROM order_log_lines WHERE po_number <> ''
                             ORDER BY sheet_row DESC""").fetchall():
        out.setdefault(_w(r["po_number"]), r["order_number"])          # the newest order with this PO
    return out


def _picklist_rows(conn) -> dict[int, str]:
    """{In/Out row: SKU} of the picklists saved from the platform. Their row numbers are from when they were saved
    (rows deleted / moved by hand in the sheet shift them): a row counts only while it still has that SKU."""
    out: dict[int, str] = {}
    for p in conn.execute("""SELECT first_row, rows, items FROM picklists WHERE status = 'sent'
                             AND first_row IS NOT NULL""").fetchall():
        for i, it in enumerate((p["items"] or [])[:p["rows"] or 0]):
            out[p["first_row"] + i] = str(it.get("sku", "")).upper()
    return out


def _saved_here(picked: dict[int, str], m: dict[str, Any]) -> bool:
    return picked.get(m["sheet_row"]) == str(m["sku"] or "").upper()


def _tally_marks(conn) -> dict[int, dict[str, Any]]:
    """{In/Out row: the "entered in Tally" mark of its sale} (Accounts page; only sales since its start date)."""
    from app.accounts import entries
    try:
        got = entries(conn, "sale", "all")["rows"]
    except DashboardError:
        conn.rollback()
        return {}
    return {i["row"]: g["tally"] for g in got if g["tally"] for i in g["items"]}


def _tally_error(t: dict[str, Any]) -> EditError:
    v = f" (voucher {t['voucher']})" if t.get("voucher") else ""
    return EditError(f"This dispatch is marked as entered in Tally{v} by {t['by']}. Nothing was changed: press Undo on "
                     "the Accounts page first (and correct Tally too), then change it here.", 403, {"code": "tally"})


def _tally(conn, rows: list[int]) -> dict[str, Any] | None:
    marks = _tally_marks(conn)
    return next((marks[r] for r in rows if r in marks), None)


def _accounts_start(today: date) -> date | None:
    from app.accounts import start_date
    try:
        return start_date(today)
    except DashboardError:
        return None


# --------------------------------------------------------------------------- the list
def listing(conn, q: str = "", days: int | None = 90, today: date | None = None) -> list[dict[str, Any]]:
    """Every dispatch (newest first, at most LIST_LIMIT), with its items, value, order, and marks."""
    today = today or date.today()
    since = today - timedelta(days=days) if days else date(2000, 1, 1)
    ms = conn.execute("""
        SELECT m.*, coalesce(nullif(m.part_number, ''), p.part_number, '') AS pn,
               coalesce(nullif(m.description, ''), p.description, '') AS descr
        FROM stock_moves m
        LEFT JOIN LATERAL (SELECT part_number, description FROM products WHERE upper(sku) = upper(m.sku)
                           ORDER BY is_active DESC, id DESC LIMIT 1) p ON true
        WHERE m.source = 'manual' AND m.direction = 'Out' AND m.qty > 0 AND m.party <> ''
          AND (m.move_date >= %s OR m.move_date IS NULL)
        ORDER BY m.sheet_row""", (since,)).fetchall()
    po2order, picked, marks = _po2order(conn), _picklist_rows(conn), _tally_marks(conn)
    conn.commit()
    groups: dict[tuple, dict[str, Any]] = {}
    for m in ms:
        if not is_dispatch(m):
            continue
        k = gkey(m)
        g = groups.get(k)
        if g is None:
            g = groups[k] = {"date": m["move_date"].isoformat() if m["move_date"] else None, "date_text": m["date_text"],
                             "client": m["party"].strip(), "po": (m["ref"] or "").strip(),
                             "invoice": (m["invoice_no"] or "").strip(), "order_number": po2order.get(_w(m["ref"]), ""),
                             "items": [], "qty": Decimal(0), "value": Decimal(0), "no_price": False,
                             "saved_here": False, "tally": None}
        g["items"].append({"row": m["sheet_row"], "sku": m["sku"], "part_number": m["pn"], "description": m["descr"],
                           "make": m["make"] or "", "qty": _n(m["qty"]),
                           "unit_price": _n(m["unit_price"]) if m["unit_price"] is not None else None})
        g["qty"] += m["qty"]
        g["value"] += m["qty"] * (m["unit_price"] or 0)
        g["no_price"] = g["no_price"] or not m["unit_price"]
        g["saved_here"] = g["saved_here"] or _saved_here(picked, m)
        g["tally"] = g["tally"] or marks.get(m["sheet_row"])
    out = list(groups.values())
    words = [w for w in (q or "").upper().split() if w]
    if words:
        out = [g for g in out if all(w in " ".join([g["client"], g["po"], g["invoice"], g["order_number"]] +
                                                  [f"{i['sku']} {i['part_number']}" for i in g["items"]]).upper()
                                     for w in words)]
    for g in out:
        rws = [i["row"] for i in g["items"]]
        g["rows"] = f"{min(rws)}–{max(rws)}" if len(rws) > 1 else str(rws[0])
        g["qty"], g["value"] = _n(g["qty"]), _n(g["value"])
    out.sort(key=lambda g: (g["date"] or "", min(i["row"] for i in g["items"])), reverse=True)
    return out[:LIST_LIMIT]


# --------------------------------------------------------------------------- one dispatch
def _group(conn, rows: list[int]) -> list[dict[str, Any]]:
    """Every In/Out row of the dispatch these rows belong to (all of them rows of ONE dispatch), by row."""
    want = sorted({int(r) for r in rows})
    if not want or len(want) > MAX_ROWS:
        raise EditError("Choose the dispatch (its rows).")
    got = {m["sheet_row"]: m for m in conn.execute(
        "SELECT * FROM stock_moves WHERE source = 'manual' AND sheet_row = ANY(%s)", (want,)).fetchall()}
    for r in want:
        if r not in got or not is_dispatch(got[r]):
            conn.commit()
            raise EditError(f"In/Out row {r} is not this dispatch any more (rows changed or moved meanwhile). "
                            "Nothing was changed: look again.", 409, {"code": "changed"})
    keys = {gkey(m) for m in got.values()}
    if len(keys) > 1:
        conn.commit()
        raise EditError("These rows are not one dispatch (different client, PO, invoice no. or date).")
    key = keys.pop()
    first = got[want[0]]
    same = conn.execute("""SELECT * FROM stock_moves WHERE source = 'manual' AND direction = 'Out'
                           AND (move_date = %s OR (move_date IS NULL AND date_text = %s)) ORDER BY sheet_row""",
                        (first["move_date"], first["date_text"])).fetchall()
    conn.commit()
    return [m for m in same if is_dispatch(m) and gkey(m) == key]


def _counts_for(conn, rows: list[int]) -> tuple[dict[int, list[dict[str, Any]]], dict[int, str]]:
    """({In/Out row: the order items it counts as sent for}, {row: why only its price / invoice no. can change}).
    The same matching as "sent" everywhere (PO + SKU first, then client + SKU)."""
    from app.dashboard import _order_lines
    want = set(rows)
    counts: dict[int, list[dict[str, Any]]] = defaultdict(list)
    items: dict[str, set[str]] = defaultdict(set)      # order -> base SKUs this dispatch counts for
    by_row: dict[int, list[tuple[str, str]]] = defaultdict(list)
    for ln in _order_lines(conn):
        for orow, q, how in ln["takes"]:
            if orow in want:
                counts[orow].append({"order_number": ln["order_number"], "sku": ln["sku"], "order_row": ln["sheet_row"],
                                     "qty": _n(q), "how": how})
                items[ln["order_number"].upper()].add(base_sku(ln["sku"]))
                by_row[orow].append((ln["order_number"], base_sku(ln["sku"])))
    locked: dict[int, str] = {}
    if items:
        nums = list(items)
        hit: dict[tuple[str, str], str] = {}
        for r in conn.execute("""SELECT order_number, items, status FROM order_returns WHERE upper(order_number) = ANY(%s)
                                 AND status <> 'cancelled'""", (nums,)).fetchall():
            for it in r["items"] or []:
                hit.setdefault((r["order_number"].upper(), base_sku(it.get("sku", ""))),
                               f"has a return (RETURN-{r['order_number']}, {r['status']})")
        for r in conn.execute("""SELECT order_number, items FROM order_replacements WHERE upper(order_number) = ANY(%s)
                                 AND status = 'sent'""", (nums,)).fetchall():
            for it in r["items"] or []:
                hit.setdefault((r["order_number"].upper(), base_sku(it.get("was_sku") or it.get("sku", ""))),
                               f"was replaced (REPLACE-{r['order_number']})")
        for orow, lst in by_row.items():
            for num, sku in lst:
                why = hit.get((num.upper(), sku))
                if why:
                    locked[orow] = f"{sku} of order {num} {why}"
                    break
    conn.commit()
    return dict(counts), locked


def _item(m: dict[str, Any], prods: dict[str, dict[str, Any]]) -> dict[str, Any]:
    p = prods.get(m["sku"].upper(), {})
    return {"row": m["sheet_row"], "sku": m["sku"], "part_number": m["part_number"] or p.get("part_number") or "",
            "description": m["description"] or p.get("description") or "", "make": m["make"] or p.get("make") or "",
            "qty": _n(m["qty"]), "unit_price": _n(m["unit_price"]) if m["unit_price"] is not None else None}


def preview(conn, rows: list[int], user: dict[str, Any] | None, today: date | None = None) -> dict[str, Any]:
    """The dispatch as In/Out has it now (every row), the stock now of its items, the orders it counts for, and
    whether it can be changed."""
    u, today = _user(user), today or date.today()
    ms = _group(conn, rows)
    first = ms[0]
    rws = [m["sheet_row"] for m in ms]
    t = _tally(conn, rws)
    counts, locked = _counts_for(conn, rws)
    prods = _products(conn, [m["sku"] for m in ms])
    picked = _picklist_rows(conn)
    conn.commit()
    why = ("Dispatches are changed by staff and admins." if u["role"] not in ROLES else
           str(_tally_error(t)) if t else "")
    start = _accounts_start(today)
    items = []
    for m in ms:
        it = _item(m, prods)
        it["counts_for"] = counts.get(m["sheet_row"], [])
        it["locked"] = locked.get(m["sheet_row"], "")
        items.append(it)
    return {"client": first["party"].strip(), "po": (first["ref"] or "").strip(), "invoice": (first["invoice_no"] or "").strip(),
            "date": first["move_date"].isoformat() if first["move_date"] else None, "date_text": first["date_text"],
            "items": items, "stock": _stock(conn, [m["sku"] for m in ms]), "tally": t,
            "saved_here": any(_saved_here(picked, m) for m in ms),
            "before_accounts": bool(start and first["move_date"] and first["move_date"] < start),
            "accounts_start": start.isoformat() if start else None,
            "can_change": not why, "why_not": why}


def _same_as_shown(ms: list[dict[str, Any]], body: dict[str, Any]) -> None:
    shown = sorted(int(x) for x in body.get("shown") or [])
    if shown != [m["sheet_row"] for m in ms]:
        raise EditError("Nothing was changed: the dispatch's rows changed since you opened it (a row was added, deleted "
                        "or moved). Look at it again.", 409, {"code": "changed"})
    was = body.get("was") or {}
    first = ms[0]
    bad = []
    if str(was.get("client") or "").strip() != first["party"].strip():
        bad.append("client")
    if _w(was.get("po")) != _w(first["ref"]):
        bad.append("PO")
    if _w(was.get("invoice")) != _w(first["invoice_no"]):
        bad.append("invoice no.")
    if str(was.get("date_text") or "") != first["date_text"]:
        bad.append("date")
    items = {int(i.get("row", 0)): i for i in was.get("items") or [] if isinstance(i, dict)}
    for m in ms:
        i = items.get(m["sheet_row"])
        if (i is None or str(i.get("sku") or "").upper() != m["sku"].upper() or _fmt(_dec(i.get("qty"))) != _q(m["qty"])
                or _fmt(_dec(i.get("unit_price"))) != _q(m["unit_price"])):
            bad.append(f"row {m['sheet_row']}")
    if bad:
        raise EditError("Nothing was changed: the dispatch was changed meanwhile (" + ", ".join(bad[:5]) + "). Look at it "
                        "again.", 409, {"code": "changed"})


def _ddate(v: Any, today: date) -> date:
    try:
        d = date.fromisoformat(str(v or ""))
    except ValueError:
        raise EditError("The dispatch date is not a date.") from None
    if d > today:
        raise EditError("The dispatch date can't be after today.")
    if d.year < 2000:
        raise EditError("The dispatch date is too old.")
    return d


def _client_check(conn, client: str, clients: list[str] | None) -> str:
    """The client as column K's list spells it; refused when the list is known and has no such name."""
    from app.picklist_save import _same_name, client_for
    if clients is None:
        return client
    hit = next((c for c in clients if _same_name(c, client)), None)
    if hit:
        return hit
    s = client_for(conn, client, clients)
    raise EditError(f'"{client}" is not in In/Out\'s client list (column K). ' +
                    (f'Closest name: "{s["name"]}".' if s.get("name") else "Pick the name from the list."),
                    422, {"code": "client_not_in_list", "suggest": s.get("name")})


# --------------------------------------------------------------------------- edit
def edit(conn, sheet, body: dict[str, Any], user: dict[str, Any] | None, clients=None,
         today: date | None = None) -> dict[str, Any]:
    """body: {request_id, shown: [every row shown], was: {client, po, invoice, date_text, items: [{row, sku, qty,
    unit_price}]}, client, po, invoice_no, date (YYYY-MM-DD), items: [{row, sku, qty, unit_price}], note}.
    Only the cells that changed are written. sheet = LocalPurchaseSheet (its "edit"); clients() -> column K's names
    (None = any name / not known), asked only when the client changes."""
    from app.local_purchase_sheet import LocalPurchaseSheetError, LocalPurchaseSheetNoAnswer
    u, today = _user(user), today or date.today()
    _check_role(u)
    rid = _rid(body.get("request_id"))
    if any(e["status"] == "written" for e in _earlier(conn, rid)):
        return {"status": "ok", "cells": 0, "already": True}
    ms = _group(conn, body.get("shown") or [])
    _same_as_shown(ms, body)
    t = _tally(conn, [m["sheet_row"] for m in ms])
    if t:
        raise _tally_error(t)
    first = ms[0]
    client = _txt(body.get("client"), 200)
    po = _txt(body.get("po"), 80)
    inv = _txt(body.get("invoice_no"), 60)
    if not client:
        raise EditError("Choose the client.")
    if not po and (first["ref"] or "").strip():
        raise EditError("Type the PO number.")
    if not_a_supplier(client, po) or RETURN_OR_REPLACE_REF.match(po):
        raise EditError(f'"{client}" / "{po}" is not a sale to a client (stock corrections, transfers, kits, returns and '
                        "replacements are not changed here).")
    new_date = _ddate(body.get("date"), today)
    items = {}
    for i in body.get("items") or []:
        row = i.get("row") if isinstance(i, dict) else None
        if not isinstance(row, int) or row in items:
            raise EditError("Every item of the dispatch is needed once.")
        items[row] = i
    if sorted(items) != [m["sheet_row"] for m in ms]:
        raise EditError("Every item of the dispatch is needed once (to take an item out, use Delete).")
    new: dict[int, dict[str, Any]] = {}
    for m in ms:
        i = items[m["sheet_row"]]
        sku = _txt(i.get("sku"), 40).upper()
        if not sku:
            raise EditError(f"Row {m['sheet_row']}: type the SKU.")
        qty = _num(i.get("qty"), f"Row {m['sheet_row']}: qty")
        if not (0 < qty <= MAX_QTY):
            raise EditError(f"Row {m['sheet_row']}: the qty must be more than 0 (to take an item out, use Delete).")
        price = None if i.get("unit_price") in (None, "") else _num(i.get("unit_price"), f"Row {m['sheet_row']}: price")
        if price is not None and not (0 <= price <= MAX_PRICE):
            raise EditError(f"Row {m['sheet_row']}: the price can't be negative.")
        new[m["sheet_row"]] = {"sku": sku, "qty": qty, "price": price}
    prods = _products(conn, [n["sku"] for n in new.values()])
    unknown = sorted({n["sku"] for n in new.values() if n["sku"] not in prods})
    if unknown:
        raise EditError(f"{', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not in the item list.")

    client_changed = client != first["party"].strip()       # the exact name (a spelling fix is a change too)
    po_changed = po != (first["ref"] or "").strip()
    inv_changed = inv != (first["invoice_no"] or "").strip()
    date_changed = new_date != first["move_date"]
    if client_changed:
        client = _client_check(conn, client, clients() if callable(clients) else clients)
        client_changed = client != first["party"].strip()
    # an item with a return / replacement: only its price and the invoice no. change (they count on what was sent)
    _, locked = _counts_for(conn, [m["sheet_row"] for m in ms])
    for m in ms:
        n = new[m["sheet_row"]]
        why = locked.get(m["sheet_row"])
        if why and (client_changed or po_changed or date_changed or n["sku"] != m["sku"].upper()
                    or _fmt(n["qty"]) != _q(m["qty"])):
            raise EditError(f"Nothing was changed: {why}. Only its price and the invoice no. can be changed here.")

    note = _txt(body.get("note"), 150)
    note = f"{NOTE} changed" + (f" · {note}" if note else "")
    payload, ids, todo = [], [], []
    with conn.transaction():
        for m in ms:
            row, n = m["sheet_row"], new[m["sheet_row"]]
            sets: dict[str, Any] = {}
            cells: list[tuple[str, Any, Any]] = []            # (col, old shown, new shown)
            if client_changed:
                sets["K"] = client
                cells.append(("K", m["party"], client))
            if po_changed:
                sets["J"] = po
                cells.append(("J", m["ref"] or "", po))
            if inv_changed:
                sets["L"] = inv
                cells.append(("L", m["invoice_no"] or "", inv))
            if date_changed:
                sets["D"] = new_date.isoformat()
                cells.append(("D", m["date_text"], f"{new_date:%d/%m/%Y}"))
            if n["sku"] != m["sku"].upper():
                sets["B"] = n["sku"]
                cells.append(("B", m["sku"], n["sku"]))
            if _fmt(n["qty"]) != _q(m["qty"]):
                sets["E"] = float(n["qty"])
                cells.append(("E", m["qty_text"], n["qty"]))
            if _fmt(n["price"]) != _q(m["unit_price"]):
                sets["N"] = "" if n["price"] is None else float(n["price"])
                cells.append(("N", _q(m["unit_price"]), n["price"]))
            if not sets:
                continue
            expect = {"B": m["sku"], "C": "Out", "D": m["date_text"], "E": m["qty_text"], "K": m["party"],
                      "L": m["invoice_no"] or ""}
            if not ISO_DATE.match(m["ref"] or ""):          # a PO the sheet turned into a date: its text can't be checked
                expect["J"] = m["ref"] or ""
            if "N" in sets:
                expect["N"] = _q(m["unit_price"])
            payload.append({"row": row, "expect": expect, "set": sets})
            for col, old, nv in cells:
                ids.append(_log(conn, rid, u, INOUT_TAB, row, col, FIELDS[col], client, n["sku"], old, nv, note=note))
            todo.append((m, n))
    if not payload:
        raise EditError("Nothing was changed.")
    _send(conn, ids, lambda: sheet.edit(str(rid), INOUT_TAB, payload), LocalPurchaseSheetNoAnswer, LocalPurchaseSheetError)
    _mark(conn, ids, "written")
    with conn.transaction():
        for m, n in todo:
            p = prods[n["sku"]]
            conn.execute(
                """UPDATE stock_moves SET party = %s, ref = %s, invoice_no = %s, move_date = %s, date_text = %s,
                       sku = %s, qty = %s, qty_text = %s, unit_price = %s,
                       part_number = CASE WHEN sku = %s THEN part_number ELSE %s END,
                       description = CASE WHEN sku = %s THEN description ELSE %s END,
                       make = CASE WHEN sku = %s THEN make ELSE %s END
                    WHERE source = 'manual' AND sheet_row = %s""",
                (client if client_changed else m["party"], po if po_changed else m["ref"],
                 inv if inv_changed else m["invoice_no"],
                 new_date if date_changed else m["move_date"], f"{new_date:%d/%m/%Y}" if date_changed else m["date_text"],
                 n["sku"], n["qty"], _fmt(n["qty"]), n["price"],
                 n["sku"], p["part_number"] or "", n["sku"], p["description"] or "", n["sku"], p["make"] or "",
                 m["sheet_row"]))
        _picklists_follow_edit(conn, {m["sheet_row"]: {**n, "old_sku": m["sku"]} for m, n in todo},
                               client=client if client_changed else None, po=po if po_changed else None,
                               new_date=new_date if date_changed else None)
    return {"status": "ok", "cells": len(ids), "rows": len(payload),
            "changes": _changes_text(ms, new, client if client_changed else None, po if po_changed else None,
                                     inv if inv_changed else None, new_date if date_changed else None)}


def _changes_text(ms, new, client, po, inv, new_date) -> list[str]:
    """What changed, in words (for the WhatsApp correction message)."""
    first = ms[0]
    out = []
    if client is not None:
        out.append(f"Client: {first['party'].strip()} → {client}")
    if po is not None:
        out.append(f"PO: {(first['ref'] or '').strip() or '–'} → {po or '–'}")
    if inv is not None:
        out.append(f"Invoice no.: {(first['invoice_no'] or '').strip() or '–'} → {inv or '–'}")
    if new_date is not None:
        out.append(f"Date: {first['date_text']} → {new_date:%d/%m/%Y}")
    for m in ms:
        n = new[m["sheet_row"]]
        parts = []
        if n["sku"] != m["sku"].upper():
            parts.append(f"SKU {m['sku']} → {n['sku']}")
        if _fmt(n["qty"]) != _q(m["qty"]):
            parts.append(f"Qty {_q(m['qty'])} → {_fmt(n['qty'])}")
        if _fmt(n["price"]) != _q(m["unit_price"]):
            parts.append(f"Price {_q(m['unit_price']) or '–'} → {_fmt(n['price']) or '–'}")
        if parts:
            out.append(f"{m['sku']}: " + ", ".join(parts))
    return out


def _picklists(conn, rows: list[int]) -> list[dict[str, Any]]:
    lo, hi = min(rows), max(rows)
    return conn.execute("""SELECT * FROM picklists WHERE status = 'sent' AND first_row IS NOT NULL
                           AND first_row <= %s AND first_row + coalesce(rows, 1) - 1 >= %s""", (hi, lo)).fetchall()


def _picklists_follow_edit(conn, new: dict[int, dict[str, Any]], client: str | None = None, po: str | None = None,
                           new_date: date | None = None) -> None:
    """A platform picklist's items follow the edit (SKU / qty / price), so "WhatsApp again" sends the right thing.
    A new client / PO / date too: its Edit / Delete buttons check that the rows they open are still this picklist's."""
    from app.picklist_link import item_changed
    if not new:
        return
    for p in _picklists(conn, list(new)):
        items = list(p["items"] or [])
        hit = False
        for i, it in enumerate(items[:p["rows"] or 0]):
            n = new.get(p["first_row"] + i)
            # its row numbers are from when it was saved: rows deleted / moved by hand in the sheet can put another
            # dispatch's row there. Only the item that row really is follows.
            if n is None or str(it.get("sku", "")).upper() != str(n.get("old_sku", it.get("sku", ""))).upper():
                continue
            hit = True
            items[i] = {**item_changed(it, n["qty"], n["sku"]), "sku": n["sku"], "qty": float(n["qty"]),
                        "unit_price": None if n["price"] is None else float(n["price"])}
        if hit:
            conn.execute("""UPDATE picklists SET items = %s, sheet_client = coalesce(%s, sheet_client),
                                po_number = coalesce(%s, po_number), pick_date = coalesce(%s, pick_date), updated_at = now()
                            WHERE id = %s""", (json.dumps(items, default=str), client, po, new_date, p["id"]))


# --------------------------------------------------------------------------- delete
def _summary(m: dict[str, Any]) -> str:
    return (f"Out {m['sku']} × {_q(m['qty'])} on {m['date_text']} · client {m['party']} · PO {m['ref'] or '–'}"
            + (f" · invoice {m['invoice_no']}" if m["invoice_no"] else "")
            + (f" · ₹{_q(m['unit_price'])}" if m["unit_price"] is not None else ""))


def _delete_reason(reason: Any, note: Any, whole: bool) -> str:
    key = str(reason or "").strip()
    if key not in DELETE_REASONS:
        raise EditError("Choose why it is deleted: " + ", ".join(DELETE_REASONS.values()) + ".")
    note = _txt(note, 150)
    if key == "other" and not note:
        raise EditError("Write the reason in the note (you chose Other).")
    why = note if key == "other" else DELETE_REASONS[key] + (f" · {note}" if note else "")
    return f"{NOTE} {'deleted' if whole else 'items deleted'}: {why}"


LOCK_WAIT_SECONDS = 60


def delete(conn, sheet, body: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    """body: {request_id, shown: [every row shown], was: {...as for edit}, rows: [the rows to delete], reason, note}.
    sheet = PicklistSheet (its "delete_rows"). No sheet read runs meanwhile (the sync lock is held)."""
    from app.stock_sync import _run_lock
    if not _run_lock.acquire(timeout=LOCK_WAIT_SECONDS):
        raise EditError("The platform is reading the sheets right now. Nothing was deleted: press Delete again in a "
                        "minute.", 503, {"code": "busy"})
    try:
        return _delete(conn, sheet, body, user)
    finally:
        _run_lock.release()


def _delete(conn, sheet, body: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    from app.local_purchase_sheet import LocalPurchaseSheetError
    from app.order_delete import _again, _close_inout, _keep
    from app.picklist_sheet import KitSheetNoAnswer
    u = _user(user)
    _check_role(u)
    rid = _rid(body.get("request_id"))
    earlier = _earlier(conn, rid)
    if any(e["status"] == "written" for e in earlier):
        return {"status": "ok", "rows": 0, "already": True}
    want = sorted({int(x) for x in body.get("rows") or []})
    if not want:
        raise EditError("Choose the item to delete.")
    unsure = [e for e in earlier if e["status"] in ("pending", "unknown")]
    if unsure:
        # pressed again after a lost answer: the rows still as logged -> the same delete again (never twice)
        logged = {r["sheet_row"]: r for r in conn.execute(
            "SELECT sheet_row, sku, old_value FROM sheet_edits WHERE request_id = %s AND status IN ('pending', 'unknown')",
            (rid,)).fetchall()}
        now = {m["sheet_row"]: m for m in conn.execute(
            "SELECT * FROM stock_moves WHERE source = 'manual' AND sheet_row = ANY(%s)", (list(logged),)).fetchall()}
        conn.commit()
        if any(r not in now or _summary(now[r]) != logged[r]["old_value"] for r in logged):
            _mark(conn, [e["id"] for e in unsure], "written", "seen gone from the sheet after a lost answer")
            return {"status": "ok", "rows": 0, "already": True}
        ms = [now[r] for r in sorted(logged)]
        whole_ms = ms
    else:
        whole_ms = _group(conn, body.get("shown") or [])
        _same_as_shown(whole_ms, body)
        by = {m["sheet_row"]: m for m in whole_ms}
        if any(r not in by for r in want):
            raise EditError("Choose items of this dispatch.")
        ms = [by[r] for r in want]
    t = _tally(conn, [m["sheet_row"] for m in whole_ms])
    if t:
        raise _tally_error(t)
    _, locked = _counts_for(conn, [m["sheet_row"] for m in ms])
    if locked:
        r = min(locked)
        raise EditError(f"Nothing was deleted: row {r}: {locked[r]}. An item with a return / replacement can't be "
                        "deleted (cancel the return first, if it is not received yet).")
    client = ms[0]["party"].strip()
    payload = [{"row": m["sheet_row"], "expect": {"B": m["sku"], "C": "Out", "D": m["date_text"], "E": m["qty_text"],
                                                  "K": m["party"], **({} if ISO_DATE.match(m["ref"] or "") else
                                                                      {"J": m["ref"] or ""})}} for m in ms]
    if unsure:
        ids = [e["id"] for e in sorted(unsure, key=lambda e: e["id"])]
        reason = conn.execute("SELECT note FROM sheet_edits WHERE id = %s", (ids[0],)).fetchone()["note"]
        conn.commit()
        whole = reason.startswith(f"{NOTE} deleted")
    else:
        whole = len(ms) == len(whole_ms)
        reason = _delete_reason(body.get("reason"), body.get("note"), whole)
        ids = []
        with conn.transaction():
            for m in ms:
                ids.append(_log(conn, rid, u, INOUT_TAB, m["sheet_row"], "", "deleted", client, m["sku"], _summary(m), "",
                                note=reason))
    try:
        _send(conn, ids, lambda: sheet.delete_rows(str(rid), payload), KitSheetNoAnswer, LocalPurchaseSheetError)
    except EditError as exc:
        raise _again(exc) from None
    _mark(conn, ids, "written")
    gone = {m["sheet_row"]: i for m, i in zip(ms, ids)}
    with conn.transaction():
        for m in ms:
            _keep(conn, rid, u, INOUT_TAB, m["sheet_row"], client, m["sku"], dict(m), reason)
        _picklists_follow_delete(conn, rid, u, {m["sheet_row"]: m["sku"] for m in ms}, reason)
        _close_inout(conn, gone)
    return {"status": "ok", "rows": len(ms), "whole": whole,
            "deleted": [f"{m['sku']} × {_q(m['qty'])}" for m in ms]}


def _picklists_follow_delete(conn, rid, u, gone: dict[int, str], reason: str) -> None:
    """A platform picklist loses the items whose Out rows were deleted (row numbers from BEFORE the delete); one left
    with no item goes. Its first_row moves up with the other records (order_delete._close_inout)."""
    from app.order_delete import _keep
    for p in _picklists(conn, list(gone)):
        items = list(p["items"] or [])
        n = p["rows"] or 0
        keep = [it for i, it in enumerate(items)
                if not (i < n and str(gone.get(p["first_row"] + i, "")).upper() == str(it.get("sku", "")).upper())]
        if len(keep) == len(items):
            continue
        _keep(conn, rid, u, "picklists", p["first_row"], p["order_number"] or "", "", dict(p), reason)
        if keep:     # the rows left stay side by side (the rows under a deleted one move up)
            conn.execute("UPDATE picklists SET items = %s, rows = %s, updated_at = now() WHERE id = %s",
                         (json.dumps(keep, default=str), len(keep), p["id"]))
        else:
            conn.execute("DELETE FROM picklists WHERE id = %s", (p["id"],))


__all__ = ["listing", "preview", "edit", "delete", "is_dispatch", "gkey", "parse_date_text"]
