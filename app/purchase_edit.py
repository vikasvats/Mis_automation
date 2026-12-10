"""Edit / Delete a local purchase (the user's decisions of 2026-12-09, Local Purchase page).

A purchase = the In rows of In/Out (Manual)1 for one supplier, one invoice and one date (the Local purchases list's own
grouping): saved from the platform or typed with the Local Purchase form.

The user's answers:
  * Edit: party, invoice no. and invoice date (the whole purchase), and per item the SKU, the qty and the unit price;
  * Delete: one item (or several) or the whole purchase; the rows really go from In/Out (a copy of each is kept);
  * any staff (and admins), any date (not the order rule "today / yesterday");
  * a purchase marked "entered in Tally" on the Accounts page can't be changed: Undo it there first (Tally too);
  * stock that would go below 0 (it was sent out already) is shown in red, but allowed (e.g. a purchase entered twice).

How (the same safety as Edit order / Delete item):
  * The page sends back what it showed (the purchase's rows and their values). Anything different now (a row added,
    changed or moved meanwhile): nothing is written, look again.
  * The Local Purchase form's script (LocalPurchaseApi.gs) checks every row in the sheet first (SKU, In, date, qty,
    invoice, party): if ANY row differs, nothing is written / deleted. It remembers the request id, so pressing Save /
    Delete again after a lost answer never writes or deletes twice. Delete is refused when the row under a deleted row
    has a formula using the row above.
  * Every changed cell is kept in Edit history (Undo is there for edits); every deleted row is copied whole to
    deleted_rows. A delete holds the sync lock (no sheet read meanwhile), then the platform's copies follow at once.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.dashboard import NEED_INV, DashboardError, _n, not_a_supplier, party_key
from app.sheet_edit import (INOUT_TAB, MAX_PRICE, MAX_QTY, EditError, _earlier, _fmt, _log, _mark, _num, _rid, _send,
                            _txt, _user)

ROLES = ("admin", "staff")
MAX_ROWS = 100
DELETE_REASONS = {"twice": "Entered twice", "mistake": "Entered by mistake (wrong supplier / items)",
                  "not_received": "The goods did not come", "other": "Other"}
PURCHASE_NOTE = "Purchase"      # every delete note starts with it (Edit history tells purchase deletes from order ones)


def _q(v: Any) -> str:
    return _fmt(_n(v)) if v is not None else ""


def _inv(m: dict[str, Any]) -> str:
    """The invoice no. as the list shows it: column L when typed there, else column J."""
    return (m["invoice_no"] or "").strip() or (m["ref"] or "").strip()


def _inv_col(m: dict[str, Any]) -> str:
    return "L" if (m["invoice_no"] or "").strip() else "J"


def _gkey(m: dict[str, Any]) -> tuple:
    """The Local purchases list's grouping: party + invoice + date."""
    return ((m["party"] or "").strip().upper(), _inv(m).upper(), m["move_date"] or m["date_text"])


def _is_purchase(m: dict[str, Any]) -> bool:
    """The same rule as the Local purchases list: an In row with a supplier, qty above 0, not a return."""
    return (m["direction"] == "In" and bool((m["party"] or "").strip()) and m["qty"] is not None and m["qty"] > 0
            and not re.match(r"\s*RETURN", m["ref"] or "", re.I)
            and not not_a_supplier(m["party"], m["ref"], returns_too=True))


def _check_role(u: dict[str, Any]) -> None:
    if u["role"] not in ROLES:
        raise EditError("Purchases are changed by staff and admins.", 403)


def _group(conn, rows: list[int]) -> list[dict[str, Any]]:
    """Every In/Out row of the purchase these rows belong to (all of them must be rows of ONE purchase), by row."""
    want = sorted({int(r) for r in rows})
    if not want or len(want) > MAX_ROWS:
        raise EditError("Choose the purchase (its rows).")
    got = {m["sheet_row"]: m for m in conn.execute(
        "SELECT * FROM stock_moves WHERE source = 'manual' AND sheet_row = ANY(%s)", (want,)).fetchall()}
    for r in want:
        if r not in got or not _is_purchase(got[r]):
            conn.commit()
            raise EditError(f"In/Out row {r} is not this purchase any more (rows changed or moved meanwhile). "
                            "Nothing was changed: look again.", 409, {"code": "changed"})
    keys = {_gkey(m) for m in got.values()}
    if len(keys) > 1:
        conn.commit()
        raise EditError("These rows are not one purchase (different party, invoice or date).")
    key = keys.pop()
    first = got[want[0]]
    same = conn.execute("""SELECT * FROM stock_moves WHERE source = 'manual' AND direction = 'In'
                           AND upper(trim(party)) = %s AND (date_text = %s OR move_date = %s) ORDER BY sheet_row""",
                        (key[0], first["date_text"], first["move_date"])).fetchall()
    conn.commit()
    return [m for m in same if _is_purchase(m) and _gkey(m) == key]


def _tally(conn, rows: list[int]) -> dict[str, Any] | None:
    """The Accounts page's "entered in Tally" mark of the purchase that has these rows (None = not marked)."""
    from app.accounts import entries
    try:
        got = entries(conn, "purchase", "all")["rows"]
    except DashboardError:
        conn.rollback()
        return None
    s = set(rows)
    return next((g["tally"] for g in got if g["tally"] and s & {i["row"] for i in g["items"]}), None)


def _tally_error(t: dict[str, Any]) -> EditError:
    v = f" (voucher {t['voucher']})" if t.get("voucher") else ""
    return EditError(f"This purchase is marked as entered in Tally{v} by {t['by']}. Nothing was changed: press Undo "
                     "on the Accounts page first (and correct Tally too), then change it here.", 403, {"code": "tally"})


def _stock(conn, skus: list[str]) -> dict[str, float | None]:
    keys = sorted({s.upper() for s in skus if s})
    got = {r["sku"]: r["closing_stock"] for r in conn.execute(
        "SELECT sku, closing_stock FROM product_stock WHERE sku = ANY(%s)", (keys,)).fetchall()} if keys else {}
    conn.commit()
    return {k: (_n(got[k]) if got.get(k) is not None else None) for k in keys}


def _products(conn, skus: list[str]) -> dict[str, dict[str, Any]]:
    keys = sorted({s.upper() for s in skus if s})
    rows = conn.execute("""SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description,
                                  coalesce(extra->>'MAKE', '') AS make
                           FROM products WHERE upper(sku) = ANY(%s) ORDER BY upper(sku), is_active DESC, id DESC""",
                        (keys,)).fetchall() if keys else []
    conn.commit()
    return {r["sku"]: r for r in rows}


def _item(m: dict[str, Any]) -> dict[str, Any]:
    return {"row": m["sheet_row"], "sku": m["sku"], "part_number": m["part_number"], "description": m["description"],
            "make": m["make"], "qty": _n(m["qty"]), "unit_price": _n(m["unit_price"]) if m["unit_price"] is not None else None}


def preview(conn, rows: list[int], user: dict[str, Any] | None) -> dict[str, Any]:
    """The purchase as In/Out has it now (every row of it), the stock now of its items, and whether it can be changed."""
    u = _user(user)
    ms = _group(conn, rows)
    first = ms[0]
    t = _tally(conn, [m["sheet_row"] for m in ms])
    why = ("Purchases are changed by staff and admins." if u["role"] not in ROLES else
           str(_tally_error(t)) if t else "")
    return {"party": first["party"].strip(), "invoice": _inv(first), "date": first["move_date"].isoformat() if first["move_date"] else None,
            "date_text": first["date_text"], "items": [_item(m) for m in ms],
            "stock": _stock(conn, [m["sku"] for m in ms]), "tally": t, "can_change": not why, "why_not": why}


def _same_as_shown(ms: list[dict[str, Any]], body: dict[str, Any]) -> None:
    """What the page showed (body["shown"] rows, body["was"] values) must be what In/Out has now."""
    shown = sorted(int(x) for x in body.get("shown") or [])
    if shown != [m["sheet_row"] for m in ms]:
        raise EditError("Nothing was changed: the purchase's rows changed since you opened it (a row was added, deleted "
                        "or moved). Look at it again.", 409, {"code": "changed"})
    was = body.get("was") or {}
    first = ms[0]
    bad = []
    if party_key(str(was.get("party") or "")) != party_key(first["party"]):
        bad.append("party")
    if str(was.get("invoice") or "").strip().upper() != _inv(first).upper():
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
        raise EditError("Nothing was changed: the purchase was changed meanwhile (" + ", ".join(bad[:5]) + "). Look at it "
                        "again.", 409, {"code": "changed"})


def _dec(v: Any) -> Decimal | None:
    if v in (None, ""):
        return None
    try:
        return Decimal(str(v))
    except Exception:
        return None


def _date(v: Any, today: date) -> date:
    try:
        d = date.fromisoformat(str(v or ""))
    except ValueError:
        raise EditError("The invoice date is not a date.") from None
    if d > today:
        raise EditError("The invoice date can't be after today.")
    if d.year < 2000:
        raise EditError("The invoice date is too old.")
    return d


# --------------------------------------------------------------------------- edit
def edit(conn, sheet, body: dict[str, Any], user: dict[str, Any] | None, today: date | None = None) -> dict[str, Any]:
    """body: {request_id, shown: [every row of the purchase shown], was: {party, invoice, date_text, items: [{row, sku,
    qty, unit_price}]}, party, invoice_no, date (YYYY-MM-DD), items: [{row, sku, qty, unit_price}], note,
    confirm_duplicate}. Only the cells that changed are written. sheet = LocalPurchaseSheet."""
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
    party = _txt(body.get("party"), 200)
    inv = _txt(body.get("invoice_no"), 60)
    if not party:
        raise EditError("Choose the party.")
    if not inv and _inv(first):
        raise EditError('Type the invoice no. (or "NEED INVOICE").')
    if not_a_supplier(party, inv, returns_too=True) or re.match(r"\s*RETURN", inv, re.I):
        raise EditError(f'"{party}" / "{inv}" is not a supplier\'s purchase (stock corrections, transfers and returns '
                        "are not changed here).")
    new_date = _date(body.get("date"), today)
    old_date = first["move_date"]
    items = {}
    for i in body.get("items") or []:
        row = i.get("row") if isinstance(i, dict) else None
        if not isinstance(row, int) or row in items:
            raise EditError("Every item of the purchase is needed once.")
        items[row] = i
    if sorted(items) != [m["sheet_row"] for m in ms]:
        raise EditError("Every item of the purchase is needed once (to delete an item, use Delete).")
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

    party_changed = party != first["party"].strip()          # the exact name (a spelling fix is a change too)
    inv_changed = inv.upper() != _inv(first).upper()
    date_changed = new_date != old_date
    if (party_changed or inv_changed) and not NEED_INV.match(inv) and not body.get("confirm_duplicate"):
        rows_here = {m["sheet_row"] for m in ms}
        dup = [r["sheet_row"] for r in conn.execute(
            """SELECT sheet_row, party FROM stock_moves WHERE source = 'manual' AND direction = 'In'
               AND (upper(trim(ref)) = upper(%s) OR upper(trim(invoice_no)) = upper(%s))""", (inv, inv)).fetchall()
               if party_key(r["party"]) == party_key(party) and r["sheet_row"] not in rows_here]
        conn.commit()
        if dup:
            raise EditError(f"Invoice {inv} of {party} is already in In/Out (row {dup[0]}). Is this the same bill? "
                            "Save again to save it anyway.", 409, {"code": "duplicate_invoice", "rows": dup[:10]})

    note = _txt(body.get("note"), 150)
    note = "Purchase changed" + (f" · {note}" if note else "")
    payload, ids, todo = [], [], []
    with conn.transaction():
        for m in ms:
            row, n = m["sheet_row"], new[m["sheet_row"]]
            sets: dict[str, Any] = {}
            cells: list[tuple[str, str, Any, Any]] = []        # (col, field, old shown, new shown)
            if party_changed:
                sets["K"] = party
                cells.append(("K", "purchase_party", m["party"], party))
            if inv_changed:
                c = _inv_col(m)
                sets[c] = inv
                cells.append((c, "supplier_invoice", (m["invoice_no"] if c == "L" else m["ref"]) or "", inv))
            if date_changed:
                sets["D"] = new_date.isoformat()
                cells.append(("D", "purchase_date", m["date_text"], f"{new_date:%d/%m/%Y}"))
            if n["sku"] != m["sku"].upper():
                sets["B"] = n["sku"]
                cells.append(("B", "purchase_sku", m["sku"], n["sku"]))
            if _fmt(n["qty"]) != _q(m["qty"]):
                sets["E"] = float(n["qty"])
                cells.append(("E", "purchase_qty", m["qty_text"], n["qty"]))
            if _fmt(n["price"]) != _q(m["unit_price"]):
                sets["N"] = "" if n["price"] is None else float(n["price"])
                cells.append(("N", "purchase_price", _q(m["unit_price"]), n["price"]))
            if not sets:
                continue
            expect = {"B": m["sku"], "D": m["date_text"], "E": m["qty_text"], "K": m["party"]}
            for col, *_ in cells:
                if col == "J":
                    expect["J"] = m["ref"] or ""
                elif col == "L":
                    expect["L"] = m["invoice_no"] or ""
                elif col == "N":
                    expect["N"] = _q(m["unit_price"])
            payload.append({"row": row, "expect": expect, "set": sets})
            for col, field, old, nv in cells:
                ids.append(_log(conn, rid, u, INOUT_TAB, row, col, field, party, n["sku"], old, nv, note=note))
            todo.append((m, n))
    if not payload:
        raise EditError("Nothing was changed.")
    _send(conn, ids, lambda: sheet.edit(str(rid), INOUT_TAB, payload), LocalPurchaseSheetNoAnswer, LocalPurchaseSheetError)
    _mark(conn, ids, "written")
    with conn.transaction():
        for m, n in todo:
            p = prods[n["sku"]]
            col = _inv_col(m)
            conn.execute(
                f"""UPDATE stock_moves SET party = %s, {'invoice_no' if col == 'L' else 'ref'} = %s, move_date = %s,
                       date_text = %s, sku = %s, qty = %s, qty_text = %s, unit_price = %s,
                       part_number = CASE WHEN sku = %s THEN part_number ELSE %s END,
                       description = CASE WHEN sku = %s THEN description ELSE %s END,
                       make = CASE WHEN sku = %s THEN make ELSE %s END
                    WHERE source = 'manual' AND sheet_row = %s""",
                (party if party_changed else m["party"], inv if inv_changed else (m["invoice_no"] if col == "L" else m["ref"]),
                 new_date if date_changed else m["move_date"], f"{new_date:%d/%m/%Y}" if date_changed else m["date_text"],
                 n["sku"], n["qty"], _fmt(n["qty"]), n["price"],
                 n["sku"], p["part_number"] or "", n["sku"], p["description"] or "", n["sku"], p["make"] or "",
                 m["sheet_row"]))
        _entries_follow_edit(conn, ms, new, party if party_changed else None, inv if inv_changed else None,
                             new_date if date_changed else None)
    _requests_follow(conn, [m["sku"] for m in ms] + [n["sku"] for n in new.values()])
    return {"status": "ok", "cells": len(ids), "rows": len(payload)}


def _inv_key(v: Any) -> str:
    return re.sub(r"\W", "", str(v or "")).upper()


def _entry_items(conn, ms: list[dict[str, Any]]) -> dict[int, tuple[dict[str, Any], int]]:
    """{In/Out row: (the platform's saved purchase that wrote it, the place of its item)}, for the rows ms as they are
    BEFORE the change. Found by what the row is, like the Local purchases list's "Saved here": the same party, the same
    invoice no. (or a saved "NEED INVOICE" purchase of the same party and date) and the same SKU. The saved row numbers
    are from when it was saved: rows deleted / moved by hand in the sheet shift them (2026-12-10: 73 of 99 saved items
    pointed at another purchase's row), so a row number counts only as a last resort, and only for the same party, SKU
    and date. A row with no such saved item: none (nothing of the saved purchases changes for it: a saved purchase
    left as it was is better than another purchase's changed)."""
    if not ms:
        return {}
    keys = {party_key(m["party"]) for m in ms}
    saved = [e for e in conn.execute("SELECT * FROM local_purchase_entries WHERE status = 'sent' ORDER BY id").fetchall()
             if party_key(e["party"]) in keys]      # no commit: called inside the edit's / delete's transaction

    def sku_of(it: Any) -> str:
        return str((it or {}).get("sku") or "").upper()

    def qty_of(it: Any) -> Decimal | None:
        return _dec((it or {}).get("qty"))

    def covers(e: dict[str, Any], row: int) -> bool:
        return bool(e["first_row"]) and e["first_row"] <= row < e["first_row"] + (e["rows"] or len(e["items"] or []) or 1)

    taken: set[tuple[int, int]] = set()
    out: dict[int, tuple[dict[str, Any], int]] = {}
    for m in sorted(ms, key=lambda m: m["sheet_row"]):
        pk, sku, row = party_key(m["party"]), m["sku"].upper(), m["sheet_row"]
        inv = _inv_key(_inv(m))
        same = [e for e in saved if party_key(e["party"]) == pk]
        by_inv = [e for e in same if inv and _inv_key(e["invoice_no"]) == inv]
        by_day = [e for e in same if m["move_date"] and e["invoice_date"] == m["move_date"]
                  and (not (e["invoice_no"] or "").strip() or NEED_INV.match(e["invoice_no"]))]
        best = None
        for group in (by_inv, by_day):
            places = [(e, i) for e in group for i, it in enumerate(e["items"] or [])
                      if sku_of(it) == sku and (e["id"], i) not in taken]
            if places:
                # several (the same SKU twice, or the same bill saved twice): the same qty first, then the one whose
                # saved rows still cover this row, then the oldest
                best = min(places, key=lambda p: (qty_of(p[0]["items"][p[1]]) != m["qty"], not covers(p[0], row),
                                                  p[0]["id"], p[1]))
                break
        if best is None:      # last resort (the invoice no. changed by hand in the sheet): the saved row number, only
            for e in same:    # when that place is this party's same SKU on the same date (never another bill's item)
                i = row - e["first_row"] if covers(e, row) else -1
                if (0 <= i < len(e["items"] or []) and sku_of(e["items"][i]) == sku and (e["id"], i) not in taken
                        and m["move_date"] and e["invoice_date"] == m["move_date"]):
                    best = (e, i)
                    break
        if best is not None:
            taken.add((best[0]["id"], best[1]))
            out[row] = best
    return out


def _entries_follow_edit(conn, ms, new, party, inv, new_date) -> None:
    """The platform's saved purchases follow the edit (only the saved items that really are these rows)."""
    import json
    found = _entry_items(conn, ms)
    by_entry: dict[int, tuple[dict[str, Any], dict[int, dict[str, Any]]]] = {}
    for row, (e, i) in found.items():
        by_entry.setdefault(e["id"], (e, {}))[1][i] = new[row]
    for e, places in by_entry.values():
        items = list(e["items"] or [])
        for i, n in places.items():
            items[i] = {**items[i], "sku": n["sku"], "qty": float(n["qty"]),
                        "unit_price": None if n["price"] is None else float(n["price"])}
        conn.execute("""UPDATE local_purchase_entries SET items = %s, party = coalesce(%s, party),
                        invoice_no = coalesce(%s, invoice_no), invoice_date = coalesce(%s, invoice_date), updated_at = now()
                        WHERE id = %s""", (json.dumps(items, default=str), party, inv, new_date, e["id"]))


def _requests_follow(conn, skus: list[str]) -> None:
    """The Local purchase list's items follow: newly complete ones close, ones no longer fully received open again."""
    from app.local_purchase import mark_received, reopen_not_received
    try:
        reopen_not_received(conn, skus)
        mark_received(conn)
    except Exception:       # never fails the edit: the list is checked again on its next read
        conn.rollback()


# --------------------------------------------------------------------------- delete
def _summary(m: dict[str, Any]) -> str:
    return (f"In {m['sku']} × {_q(m['qty'])} on {m['date_text']} · {m['party']} · invoice {_inv(m) or '–'}"
            + (f" · ₹{_q(m['unit_price'])}" if m["unit_price"] is not None else ""))


def _delete_reason(reason: Any, note: Any, whole: bool) -> str:
    key = str(reason or "").strip()
    if key not in DELETE_REASONS:
        raise EditError("Choose why it is deleted: " + ", ".join(DELETE_REASONS.values()) + ".")
    note = _txt(note, 150)
    if key == "other" and not note:
        raise EditError("Write the reason in the note (you chose Other).")
    why = note if key == "other" else DELETE_REASONS[key] + (f" · {note}" if note else "")
    return f"{PURCHASE_NOTE} {'deleted' if whole else 'items deleted'}: {why}"


LOCK_WAIT_SECONDS = 60


def delete(conn, sheet, body: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    """body: {request_id, shown: [every row of the purchase shown], was: {...as for edit}, rows: [the rows to delete],
    reason, note}. No sheet read runs meanwhile (the sync lock is held)."""
    from app.stock_sync import _run_lock
    if not _run_lock.acquire(timeout=LOCK_WAIT_SECONDS):
        raise EditError("The platform is reading the sheets right now. Nothing was deleted: press Delete again in a "
                        "minute.", 503, {"code": "busy"})
    try:
        return _delete(conn, sheet, body, user)
    finally:
        _run_lock.release()


def _delete(conn, sheet, body: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    from app.local_purchase_sheet import LocalPurchaseSheetError, LocalPurchaseSheetNoAnswer
    from app.order_delete import _again, _close_inout, _keep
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
        # pressed again after a lost answer: the rows still as they were logged -> send the same delete again (the
        # script never deletes twice); else they are gone already (the copy was read from the sheet since)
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
            raise EditError("Choose items of this purchase.")
        ms = [by[r] for r in want]
    t = _tally(conn, [m["sheet_row"] for m in whole_ms])
    if t:
        raise _tally_error(t)
    party = ms[0]["party"].strip()
    payload = [{"row": m["sheet_row"], "expect": {"B": m["sku"], "C": m["direction"], "D": m["date_text"],
                                                  "E": m["qty_text"], "J": m["ref"] or "", "K": m["party"]}} for m in ms]
    if unsure:     # the same entries (and reason) as the first try: sent again with the same request id
        ids = [e["id"] for e in sorted(unsure, key=lambda e: e["id"])]
        reason = conn.execute("SELECT note FROM sheet_edits WHERE id = %s", (ids[0],)).fetchone()["note"]
        conn.commit()
        whole = reason.startswith(f"{PURCHASE_NOTE} deleted")
    else:
        whole = len(ms) == len(whole_ms)
        reason = _delete_reason(body.get("reason"), body.get("note"), whole)
        ids = []
        with conn.transaction():
            for m in ms:
                ids.append(_log(conn, rid, u, INOUT_TAB, m["sheet_row"], "", "deleted", party, m["sku"], _summary(m), "",
                                note=reason))
    try:
        _send(conn, ids, lambda: sheet.delete_rows(str(rid), payload), LocalPurchaseSheetNoAnswer, LocalPurchaseSheetError)
    except EditError as exc:
        raise _again(exc) from None
    _mark(conn, ids, "written")
    gone = {m["sheet_row"]: i for m, i in zip(ms, ids)}
    with conn.transaction():
        for m in ms:
            _keep(conn, rid, u, INOUT_TAB, m["sheet_row"], party, m["sku"], dict(m), reason)
        _entries_follow_delete(conn, rid, u, ms, reason)
        _close_inout(conn, gone)
    _requests_follow(conn, [m["sku"] for m in ms])
    return {"status": "ok", "rows": len(ms), "whole": whole}


def _entries_follow_delete(conn, rid, u, ms: list[dict[str, Any]], reason: str) -> None:
    """A saved purchase loses the items whose rows were deleted (ms: the rows as they were BEFORE the delete, found by
    what they are, see _entry_items); one left with no item is marked cancelled. Its first_row moves up with the other
    records (order_delete._close_inout)."""
    import json

    from app.order_delete import _keep
    by_entry: dict[int, tuple[dict[str, Any], set[int]]] = {}
    for e, i in _entry_items(conn, ms).values():
        by_entry.setdefault(e["id"], (e, set()))[1].add(i)
    for e, places in by_entry.values():
        items = list(e["items"] or [])
        keep = [it for i, it in enumerate(items) if i not in places]
        if len(keep) == len(items):
            continue
        _keep(conn, rid, u, "local_purchase_entries", e["first_row"], e["party"], "", dict(e), reason)
        if keep:
            conn.execute("UPDATE local_purchase_entries SET items = %s, rows = %s, updated_at = now() WHERE id = %s",
                         (json.dumps(keep, default=str), len(keep), e["id"]))
        else:
            conn.execute("UPDATE local_purchase_entries SET status = 'cancelled', updated_at = now() WHERE id = %s",
                         (e["id"],))


def parse_date_text(v: str) -> date | None:
    try:
        return datetime.strptime(v.strip(), "%d/%m/%Y").date()
    except (ValueError, AttributeError):
        return None

