"""Local Purchase "to buy" list: items ticked in the Picklist because they are short for an order.

Saved in PostgreSQL only - the Google Sheets are never changed. The purchase itself is saved by the user with
the Local Purchase Entry Form's own button (the platform only copies SKU / Date / Qty to paste into it).

For each item it shows the stock now, its suppliers (the last one first) and what came In since it was asked
for: In rows of In/Out (Manual)1 or IMPORT IN with a supplier, the same SKU, dated on or after the day it was
asked. Each In row is used once, the oldest request first. When the full quantity came in, the item is marked
bought by itself (unless someone put it back on the list by hand).
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.dashboard import (NEED_INV, NOT_PURCHASE, DashboardError, _n, not_a_supplier, party_key,  # noqa: F401
                           suppliers)

MAX_QTY = Decimal(100000)


def add_requests(conn, order_number: str, items: list[dict[str, Any]], note: str = "") -> dict[str, int]:
    """items: [{"sku", "qty"}]. Only SKUs of this order (Order_Log). An item already on the open list gets the new qty."""
    order_number = order_number.strip()
    if not order_number or not items:
        raise DashboardError("Choose an order and at least one item.")
    wanted: dict[str, Decimal] = {}
    for it in items:
        sku = str(it.get("sku") or "").strip().upper()
        try:
            qty = Decimal(str(it.get("qty")))
        except Exception:
            raise DashboardError(f"{sku or 'An item'}: the quantity is not a number.") from None
        if not sku:
            raise DashboardError("An item has no SKU.")
        if not (0 < qty <= MAX_QTY):
            raise DashboardError(f"{sku}: the quantity must be more than 0.")
        wanted[sku] = qty
    lines = {r["sku"].upper(): r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) sku, customer, po_number, part_number, description, make
           FROM order_log_lines WHERE upper(order_number) = upper(%s) AND upper(sku) = ANY(%s)
             AND status !~* '^\\s*CANCEL'
           ORDER BY upper(sku), sheet_row""", (order_number, list(wanted))).fetchall()}
    missing = sorted(set(wanted) - set(lines))
    if missing:
        raise DashboardError(f"{', '.join(missing)} is not in order {order_number} (or it was cancelled).")
    real = conn.execute("SELECT order_number FROM order_log_lines WHERE upper(order_number) = upper(%s) LIMIT 1",
                        (order_number,)).fetchone()["order_number"]
    conn.commit()  # the reads above opened a transaction: the writes below must be their own
    added = updated = 0
    with conn.transaction():
        for sku, qty in wanted.items():
            ln = lines[sku]
            r = conn.execute(
                """INSERT INTO purchase_requests (order_number, customer, po_number, sku, part_number, description, make, qty, note)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (order_number, sku) WHERE status = 'open'
                   DO UPDATE SET qty = EXCLUDED.qty, note = CASE WHEN EXCLUDED.note <> '' THEN EXCLUDED.note
                                 ELSE purchase_requests.note END, updated_at = now()
                   RETURNING (xmax = 0) AS inserted""",
                (real, ln["customer"], ln["po_number"], ln["sku"], ln["part_number"], ln["description"], ln["make"],
                 qty, note[:300])).fetchone()
            if r["inserted"]:
                added += 1
            else:
                updated += 1
    return {"added": added, "updated": updated}


def open_for_order(conn, order_number: str) -> dict[str, Decimal]:
    """{SKU: qty} on the open to-buy list for this order (shown in the Picklist)."""
    return {r["sku"].upper(): r["qty"] for r in conn.execute(
        "SELECT sku, qty FROM purchase_requests WHERE status = 'open' AND upper(order_number) = upper(%s)",
        (order_number,)).fetchall()}


def _received(conn, skus: list[str]) -> dict[int, list[dict[str, Any]]]:
    """{request id: [{"move": In row, "used": qty}]} - what came In for each request of these SKUs."""
    skus = sorted({s.upper() for s in skus if s})
    if not skus:
        return {}
    reqs = conn.execute("""SELECT id, sku, qty, created_at FROM purchase_requests
                           WHERE status <> 'cancelled' AND upper(sku) = ANY(%s) ORDER BY created_at, id""",
                        (skus,)).fetchall()
    if not reqs:
        return {}
    since = min(r["created_at"] for r in reqs).astimezone().date()
    pools: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in conn.execute("""SELECT sku, move_date, qty, party, ref, invoice_no, unit_price, sheet_row, source
                             FROM stock_moves WHERE direction = 'In' AND upper(sku) = ANY(%s) AND move_date >= %s
                             AND party <> '' AND qty > 0 AND ref !~* '^\\s*RETURN'
                             ORDER BY move_date, source, sheet_row""", (skus, since)).fetchall():
        if not not_a_supplier(m["party"], m["ref"]):   # STOCK CORRECTION, OLD STOCK, ITR CONVERT, REVERSE BOM ... never "came in"
            pools[m["sku"].upper()].append({"m": m, "left": m["qty"]})
    out: dict[int, list[dict[str, Any]]] = {}
    for r in reqs:  # the oldest request first; each In row is used once
        asked, need, got = r["created_at"].astimezone().date(), r["qty"], []
        for e in pools.get(r["sku"].upper(), []):
            if need <= 0:
                break
            if e["left"] <= 0 or e["m"]["move_date"] < asked:
                continue
            q = min(e["left"], need)
            e["left"] -= q
            need -= q
            got.append({"move": e["m"], "used": q})
        out[r["id"]] = got
    return out


def mark_received(conn) -> int:
    """Open items whose full quantity came In: marked bought (by the platform). Returns how many."""
    open_ = conn.execute("SELECT id, sku, qty FROM purchase_requests WHERE status = 'open' AND NOT auto_off").fetchall()
    if not open_:
        conn.commit()
        return 0
    rec = _received(conn, [r["sku"] for r in open_])
    done = [r["id"] for r in open_ if sum((g["used"] for g in rec.get(r["id"], [])), Decimal(0)) >= r["qty"]]
    conn.commit()
    if done:
        with conn.transaction():
            conn.execute("""UPDATE purchase_requests SET status = 'bought', bought_how = 'auto', updated_at = now()
                            WHERE id = ANY(%s) AND status = 'open'""", (done,))
    return len(done)


def reopen_not_received(conn, skus: list[str]) -> int:
    """Items the platform marked received (bought_how auto) whose In rows were deleted or lowered since (Edit / Delete
    purchase): open again when the full quantity no longer came in. Returns how many."""
    keys = sorted({s.upper() for s in skus if s})
    if not keys:
        return 0
    auto = conn.execute("""SELECT id, sku, qty FROM purchase_requests WHERE status = 'bought' AND bought_how = 'auto'
                           AND upper(sku) = ANY(%s)""", (keys,)).fetchall()
    if not auto:
        conn.commit()
        return 0
    rec = _received(conn, keys)
    back = [r["id"] for r in auto if sum((g["used"] for g in rec.get(r["id"], [])), Decimal(0)) < r["qty"]]
    conn.commit()
    n = 0
    with conn.transaction():
        for i in back:   # not when the same order + SKU is open again already (one open item per order + SKU)
            n += conn.execute("""UPDATE purchase_requests p SET status = 'open', bought_how = '', updated_at = now()
                                 WHERE id = %s AND status = 'bought' AND NOT EXISTS (SELECT 1 FROM purchase_requests o
                                   WHERE o.status = 'open' AND o.order_number = p.order_number AND o.sku = p.sku)""",
                              (i,)).rowcount
    return n


def _order_need(conn) -> dict[tuple[str, str], dict[str, Any]]:
    """{(ORDER, SKU): {"short", "closed"}} for every open order line: what the order still has to get bought
    (still to send - free stock, as in the Picklist). An (order, SKU) not in it = everything was sent."""
    from app.dashboard import cached, pending_orders
    need: dict[tuple[str, str], dict[str, Any]] = {}
    for o in cached(conn, "pending_orders", lambda c: pending_orders(c)):
        for ln in o["lines"]:
            k = (o["order_number"].upper(), ln["sku"].upper())
            e = need.setdefault(k, {"short": Decimal(0), "closed": True})
            if ln["closed"]:
                continue
            e["closed"] = False
            # SHARED stock (older orders first), as on Shortages: buying counts every open order together
            e["short"] += max(Decimal(str(ln["pending"])) - max(Decimal(str(ln["free_shared"] or 0)), Decimal(0)), Decimal(0))
    return need


def _not_needed(need: dict, order_number: str, sku: str) -> str:
    """Why an OPEN to-buy item is not needed any more ("" = still needed): the platform never removes it by itself."""
    e = need.get((order_number.upper(), sku.upper()))
    if e is None:
        return "sent"          # the order's item was sent (from other stock)
    if e["closed"]:
        return "closed"        # marked "won't deliver"
    if e["short"] <= 0:
        return "stock"         # the free stock now covers it
    return ""


def list_requests(conn, status: str = "open", limit: int = 500) -> list[dict[str, Any]]:
    from app.stock_sync import stock_for
    where = {"open": "status = 'open'", "done": "status <> 'open'", "all": "true"}.get(status, "status = 'open'")
    rows = conn.execute(f"SELECT * FROM purchase_requests WHERE {where} ORDER BY created_at DESC, id DESC LIMIT %s",
                        (limit,)).fetchall()
    skus = sorted({r["sku"].upper() for r in rows})
    stock = stock_for(conn, skus)
    sup = suppliers(conn, skus)
    rec = _received(conn, skus)
    need = _order_need(conn) if any(r["status"] == "open" for r in rows) else {}
    out = []
    for r in rows:
        got = rec.get(r["id"], [])
        received = sum((g["used"] for g in got), Decimal(0))
        out.append({
            "not_needed": _not_needed(need, r["order_number"], r["sku"]) if r["status"] == "open" else "",
            "id": r["id"], "order_number": r["order_number"], "customer": r["customer"], "po_number": r["po_number"],
            "sku": r["sku"], "part_number": r["part_number"], "description": r["description"], "make": r["make"],
            "qty": _n(r["qty"]), "received": _n(received), "left": _n(max(r["qty"] - received, Decimal(0))),
            "note": r["note"], "status": r["status"], "bought_how": r["bought_how"], "auto_off": r["auto_off"],
            "created_at": r["created_at"].astimezone().isoformat(), "updated_at": r["updated_at"].astimezone().isoformat(),
            "stock": _n(stock.get(r["sku"].upper())), "suppliers": sup.get(r["sku"].upper(), [])[:5],
            "came_in": [{"date": g["move"]["move_date"].isoformat(), "qty": _n(g["used"]), "party": g["move"]["party"],
                         "invoice": g["move"]["invoice_no"] or g["move"]["ref"], "row": g["move"]["sheet_row"],
                         "import": g["move"]["source"] == "import",
                         # reminders: the invoice number is still missing / no rate was typed
                         "need_invoice": not g["move"]["invoice_no"] and (not g["move"]["ref"]
                                                                          or bool(NEED_INV.match(g["move"]["ref"]))),
                         "no_price": not g["move"]["unit_price"]} for g in got],
        })
    conn.commit()
    return out


def set_status(conn, ids: list[int], status: str) -> int:
    """By hand: bought / removed (cancelled) / back on the list (open - the platform then won't close it by itself)."""
    if status not in ("open", "bought", "cancelled"):
        raise DashboardError("Unknown status.")
    ids = [int(i) for i in ids][:500]
    if not ids:
        raise DashboardError("Choose at least one item.")
    how = {"bought": "manual"}.get(status, "")
    n = 0
    with conn.transaction():
        for i in ids:
            try:
                with conn.transaction():
                    n += conn.execute("""UPDATE purchase_requests SET status = %s, bought_how = %s,
                                         auto_off = (auto_off OR %s), updated_at = now() WHERE id = %s""",
                                      (status, how, status == "open", i)).rowcount
            except Exception as exc:  # opening again while the same order + SKU is already open
                if "purchase_requests_one_open" in str(exc):
                    raise DashboardError("That item is already on the open list for this order.") from None
                raise
    return n


# --------------------------------------------------------------------------- save to In/Out (Manual)1
# Names in the party dropdown that are not a supplier (stock corrections, transfers ...): not offered for a purchase
# (NOT_PURCHASE / not_a_supplier live in app.dashboard: the same rule everywhere).
_parties_cache: dict[str, Any] = {"at": 0.0, "list": None, "k_checked": False}
PARTIES_TTL = 300   # seconds; "Reload" on the form asks again
OLD_SCRIPT = ("The Local Purchase form's script (LocalPurchaseApi.gs) must be updated before the platform saves purchases: "
              "the old one could leave half-written rows when the sheet refuses the party name. Nothing was saved. "
              "Paste the new LocalPurchaseApi.gs and deploy a new version (same link), or use the form's own button.")


def parties(sheet, conn, skus: list[str] | None = None, refresh: bool = False) -> dict[str, Any]:
    """The form's party dropdown without the non-supplier names, the items' suppliers (the last one first) on top."""
    now = time.time()
    if refresh or _parties_cache["list"] is None or now - _parties_cache["at"] > PARTIES_TTL:
        lst = sheet.parties()
        _parties_cache.update(at=now, list=lst, k_checked=getattr(sheet, "k_checked", False) is True)
    allp = [p for p in _parties_cache["list"] if not NOT_PURCHASE.search(p)]
    sup = suppliers(conn, skus or [])
    conn.commit()
    keys = {party_key(p): p for p in allp}
    top: list[str] = []
    for s in sorted((s for lst in sup.values() for s in lst), key=lambda s: s["last_date"] or "", reverse=True):
        p = keys.get(party_key(s["party"]))
        if p and p not in top:
            top.append(p)
    return {"parties": allp, "suggested": top}


def clear_parties_cache() -> None:
    _parties_cache.update(at=0.0, list=None, k_checked=False)


def _check_entry(conn, data: dict[str, Any], party_list: list[str], today: date) -> dict[str, Any]:
    party = " ".join(str(data.get("party") or "").split())
    if not party:
        raise DashboardError("Choose the party.")
    if party not in party_list:
        raise DashboardError(f'"{party}" is not in the party list. Add it to the Client / Party Name dropdown of the '
                             'Local Purchase Entry Form, then press Reload.')
    if NOT_PURCHASE.search(party):
        raise DashboardError(f'"{party}" is not a supplier.')
    inv = " ".join(str(data.get("invoice_no") or "").split())
    if not inv:
        raise DashboardError("Write the invoice number, or NEED INVOICE.")
    if len(inv) > 60:
        raise DashboardError("The invoice number is too long.")
    try:
        inv_date = date.fromisoformat(str(data.get("invoice_date") or ""))
    except ValueError:
        raise DashboardError("Give the invoice date.") from None
    if inv_date > today:
        raise DashboardError("The invoice date is in the future.")
    if inv_date < today - timedelta(days=366):
        raise DashboardError("The invoice date is more than a year ago.")
    items = data.get("items") or []
    if not items:
        raise DashboardError("The invoice has no items.")
    if len(items) > 100:
        raise DashboardError("Too many items (max 100).")
    skus = [str(it.get("sku") or "").strip().upper() for it in items]
    known = {r["sku"] for r in conn.execute(
        "SELECT upper(sku) AS sku FROM products WHERE is_active AND upper(sku) = ANY(%s)", (skus,)).fetchall()}
    out, seen = [], set()
    for it, sku in zip(items, skus):
        if not sku:
            raise DashboardError("An item has no SKU.")
        if sku in seen:
            raise DashboardError(f"{sku} is on two rows: put the whole quantity on one row.")
        seen.add(sku)
        if sku not in known:
            raise DashboardError(f"{sku} is not in the ITEM LIST.")
        try:
            qty, price = Decimal(str(it.get("qty"))), Decimal(str(it.get("unit_price") if it.get("unit_price") not in (None, "") else "x"))
        except Exception:
            raise DashboardError(f"{sku}: give the quantity and the unit price (0 if not known).") from None
        if not (0 < qty <= MAX_QTY):
            raise DashboardError(f"{sku}: the quantity must be more than 0.")
        if price < 0:
            raise DashboardError(f"{sku}: the unit price can't be negative.")
        ids = [int(i) for i in it.get("request_ids") or []]
        out.append({"sku": sku, "qty": qty, "unit_price": price, "request_ids": ids})
    all_ids = [i for it in out for i in it["request_ids"]]
    if all_ids:
        ok = {(r["id"], r["sku"].upper()) for r in conn.execute(
            "SELECT id, sku FROM purchase_requests WHERE id = ANY(%s) AND status = 'open'", (all_ids,)).fetchall()}
        for it in out:
            for i in it["request_ids"]:
                if (i, it["sku"]) not in ok:
                    raise DashboardError(f"{it['sku']}: that to-buy item is no longer open. Reload the list.")
    conn.commit()
    return {"party": party, "invoice_no": inv, "invoice_date": inv_date, "items": out}


class RequestReused(DashboardError):
    """The same request id with DIFFERENT content: the page makes a new id (like Punch Order / Import)."""


def _same_entry(old: dict[str, Any], e: dict[str, Any]) -> bool:
    def items(lst):
        return sorted((str(it["sku"]).upper(), Decimal(str(it["qty"])), Decimal(str(it["unit_price"]))) for it in lst)
    old_items = old["items"] if isinstance(old["items"], list) else json.loads(old["items"] or "[]")
    return (old["party"] == e["party"] and old["invoice_no"] == e["invoice_no"] and old["invoice_date"] == e["invoice_date"]
            and items(old_items) == items(e["items"]))


def _light_entry(data: dict[str, Any]) -> dict[str, Any]:
    """The purchase as sent, tidied like _check_entry (no database checks): only to compare with an earlier save."""
    def num(v):
        try:
            return Decimal(str(v if v not in (None, "") else 0))
        except Exception:
            return Decimal(-1)
    try:
        d = date.fromisoformat(str(data.get("invoice_date") or ""))
    except ValueError:
        d = None
    return {"party": " ".join(str(data.get("party") or "").split()), "invoice_no": " ".join(str(data.get("invoice_no") or "").split()),
            "invoice_date": d, "items": [{"sku": str(it.get("sku") or "").strip().upper(), "qty": num(it.get("qty")),
                                          "unit_price": num(it.get("unit_price"))} for it in data.get("items") or []]}


def _sheet_entry(e: dict[str, Any]) -> dict[str, Any]:
    return {"party": e["party"], "invoice_no": e["invoice_no"], "invoice_date": e["invoice_date"].isoformat(),
            "items": [{"sku": it["sku"], "quantity": float(it["qty"]), "unit_price": float(it["unit_price"])}
                      for it in e["items"]]}


def _close_bought(conn, items: list[dict[str, Any]]) -> int:
    """The saved quantity closes the to-buy items it was for (oldest first); a part stays open with what is left
    (the In/Out read shows "x of y in")."""
    closed = 0
    for it in items:
        left = Decimal(str(it["qty"]))
        ids = [int(i) for i in it.get("request_ids") or []]
        if not ids:
            continue
        reqs = conn.execute("SELECT id, qty FROM purchase_requests WHERE id = ANY(%s) AND status = 'open' ORDER BY created_at, id",
                            (ids,)).fetchall()
        rec = _received(conn, [it["sku"]])
        for r in reqs:
            need = r["qty"] - sum((g["used"] for g in rec.get(r["id"], [])), Decimal(0))
            if left >= need:
                conn.execute("""UPDATE purchase_requests SET status = 'bought', bought_how = 'saved', updated_at = now()
                                WHERE id = %s AND status = 'open'""", (r["id"],))
                closed += 1
            left -= min(left, max(need, Decimal(0)))
    conn.commit()
    return closed


def save_entry(conn, sheet, data: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    """Check the purchase, then save it to In/Out (Manual)1 through the form's script. The same request_id twice =
    saved once. check_only: the script checks everything and writes nothing."""
    today = today or date.today()
    try:
        rid = str(uuid.UUID(str(data.get("request_id"))))
    except ValueError:
        raise DashboardError("Missing request id: reload the page.") from None
    old = conn.execute("SELECT * FROM local_purchase_entries WHERE request_id = %s", (rid,)).fetchone()
    conn.commit()
    if old and old["status"] == "sent":
        if not _same_entry(old, _light_entry(data)):     # a double click / retry: the same purchase, saved once
            raise RequestReused(f"This form was already used to save invoice {old['invoice_no']} ({old['party']}). "
                                "Nothing was saved now. Press Save again: it is saved as a new entry.")
        return {"status": "ok", "entry_id": old["id"], "first_row": old["first_row"], "rows": old["rows"],
                "warning": old["warning"], "already": True}
    plist = parties(sheet, conn)["parties"]
    if not _parties_cache["k_checked"]:
        plist = parties(sheet, conn, refresh=True)["parties"]   # updated a minute ago? ask the script again
        if not _parties_cache["k_checked"]:
            raise DashboardError(OLD_SCRIPT)
    e = _check_entry(conn, data, plist, today)
    # A retry must be the SAME purchase: if the first try was written but its answer was lost, the script answers
    # with that first save, and the platform would record (and close to-buy items for) the changed items instead.
    if old and not _same_entry(old, e):
        raise RequestReused(f"This form was already used for invoice {old['invoice_no']} ({old['party']}) and that save "
                            "did not finish. Nothing was saved now. Press Save again: it is saved as a new entry (if the "
                            "first one did reach the sheet, you will be asked about the same invoice number).")
    if data.get("check_only"):
        ans = sheet.save(rid, _sheet_entry(e), bool(data.get("confirm_duplicate")), check_only=True)
        return {**ans, "check_only": True}
    items_json = json.dumps([{**it, "qty": str(it["qty"]), "unit_price": str(it["unit_price"])} for it in e["items"]])
    with conn.transaction():
        if old:
            if old["status"] == "sending" and old["updated_at"] > datetime.now(old["updated_at"].tzinfo) - timedelta(minutes=3):
                raise DashboardError("This purchase is being saved right now. Wait a moment, then reload.")
            conn.execute("""UPDATE local_purchase_entries SET party = %s, invoice_no = %s, invoice_date = %s, items = %s,
                            status = 'sending', attempts = attempts + 1, updated_at = now() WHERE id = %s""",
                         (e["party"], e["invoice_no"], e["invoice_date"], items_json, old["id"]))
            entry_id = old["id"]
        else:
            entry_id = conn.execute(
                """INSERT INTO local_purchase_entries (request_id, status, party, invoice_no, invoice_date, items, attempts)
                   VALUES (%s, 'sending', %s, %s, %s, %s, 1) RETURNING id""",
                (rid, e["party"], e["invoice_no"], e["invoice_date"], items_json)).fetchone()["id"]
    try:
        ans = sheet.save(rid, _sheet_entry(e), bool(data.get("confirm_duplicate")))
    except Exception as exc:
        conn.rollback()
        conn.execute("UPDATE local_purchase_entries SET status = 'failed', error = %s, updated_at = now() WHERE id = %s",
                     (str(exc)[:500], entry_id))
        conn.commit()
        raise DashboardError(f"Not saved: {exc}. Nothing was lost: press Save again (it can't be saved twice).") from None
    if ans.get("status") == "duplicate_invoice":
        conn.execute("""UPDATE local_purchase_entries SET status = 'failed', duplicate_invoice = true,
                        error = 'same party and invoice no. already in In/Out', updated_at = now() WHERE id = %s""", (entry_id,))
        conn.commit()
        return {"status": "duplicate_invoice", "entry_id": entry_id, "rows": ans.get("rows"), "first_row": ans.get("first_row")}
    conn.execute("""UPDATE local_purchase_entries SET status = 'sent', first_row = %s, rows = %s, warning = %s, error = NULL,
                    sent_at = now(), updated_at = now() WHERE id = %s""",
                 (ans.get("first_row"), ans.get("rows"), ans.get("warning"), entry_id))
    conn.commit()
    closed = _close_bought(conn, e["items"])
    return {"status": "ok", "entry_id": entry_id, "first_row": ans.get("first_row"), "rows": ans.get("rows"),
            "warning": ans.get("warning"), "closed": closed}


def purchases(conn, q: str = "", days: int | None = 90, limit: int = 150) -> list[dict[str, Any]]:
    """Every local purchase in In/Out (Manual)1 (the platform's read-only copy), one entry per party + invoice + date:
    saved from the platform AND entered with the Local Purchase form directly. The LATEST ENTERED first (the lowest
    rows of the sheet): a purchase saved today with an older invoice date is at the top, not lost among older days.
    A purchase = an In row with a supplier: not a return, not OLD STOCK / INTERNAL TRANSFER / stock correction...
    "Saved here" = a purchase the platform wrote (local_purchase_entries): matched on party + invoice + SKU, because
    the row numbers change when rows above are deleted or moved in the sheet; the row number only as a last resort,
    and then only for the same party."""
    since = date.today() - timedelta(days=days) if days else date(1900, 1, 1)
    rows = conn.execute("""SELECT sheet_row, sku, move_date, date_text, qty, unit_price, party, ref, invoice_no,
                                  part_number, description, make
                           FROM stock_moves WHERE source = 'manual' AND direction = 'In' AND party <> '' AND qty > 0
                             AND ref !~* '^\\s*RETURN' AND (move_date >= %s OR move_date IS NULL)
                           ORDER BY sheet_row DESC""", (since,)).fetchall()
    saved = conn.execute("""SELECT id, party, invoice_no, invoice_date, items, first_row, rows, created_at
                            FROM local_purchase_entries WHERE status = 'sent'""").fetchall()
    conn.commit()
    inv_key = lambda v: re.sub(r"\W", "", str(v or "")).upper()  # noqa: E731
    by_inv: dict[tuple, list[dict]] = defaultdict(list)
    by_day: dict[tuple, list[dict]] = defaultdict(list)
    for s in saved:
        by_inv[(party_key(s["party"]), inv_key(s["invoice_no"]))].append(s)
        if not (s["invoice_no"] or "").strip() or NEED_INV.match(s["invoice_no"]):   # its invoice no. may be typed later
            by_day[(party_key(s["party"]), s["invoice_date"])].append(s)

    def has(s, sku: str) -> bool:
        return not s["items"] or any(str(i.get("sku") or "").upper() == sku for i in s["items"])

    def here(r) -> dict | None:
        pk, sku = party_key(r["party"]), (r["sku"] or "").upper()
        for s in by_inv.get((pk, inv_key((r["invoice_no"] or "").strip() or r["ref"])), []):
            if has(s, sku):
                return s
        # the invoice no. typed later (NEED INVOICE -> TB/0012948/26-27, by hand in the sheet): the same party, day, SKU
        for s in by_day.get((pk, r["move_date"]), []) if r["move_date"] else []:
            if has(s, sku):
                return s
        row = r["sheet_row"]
        return next((s for s in saved if s["first_row"] and s["first_row"] <= row < s["first_row"] + (s["rows"] or 1)
                     and party_key(s["party"]) == pk), None)
    words = [w for w in (q or "").upper().split() if w]
    groups: dict[tuple, dict[str, Any]] = {}
    for r in rows:
        if not_a_supplier(r["party"], r["ref"], returns_too=True):   # a client's return may still need a Tally entry
            continue
        inv = (r["invoice_no"] or "").strip() or (r["ref"] or "").strip()
        need = not (r["invoice_no"] or "").strip() and (not (r["ref"] or "").strip() or bool(re.match(r"\s*NEED\s*INV", r["ref"], re.I)))
        key = (r["party"].strip().upper(), inv.upper(), r["move_date"] or r["date_text"])
        g = groups.setdefault(key, {"date": r["move_date"].isoformat() if r["move_date"] else None, "date_text": r["date_text"],
                                    "party": r["party"].strip(), "invoice": inv, "need_invoice": False, "no_price": False,
                                    "value": Decimal(0), "items": [], "saved_here": False})
        s = here(r)
        g["saved_here"] = g["saved_here"] or bool(s)
        g["need_invoice"] = g["need_invoice"] or need
        g["no_price"] = g["no_price"] or not r["unit_price"]
        g["value"] += (r["qty"] or 0) * (r["unit_price"] or 0)
        g["items"].append({"row": r["sheet_row"], "sku": r["sku"], "part_number": r["part_number"], "description": r["description"],
                           "make": r["make"], "qty": float(r["qty"]), "unit_price": float(r["unit_price"]) if r["unit_price"] else None})
    out = []
    for g in groups.values():
        hay = " ".join([g["party"], g["invoice"]] + [f"{i['sku']} {i['part_number']} {i['description']}" for i in g["items"]]).upper()
        if words and not all(w in hay for w in words):
            continue
        g["items"].sort(key=lambda i: i["row"])
        rws = [i["row"] for i in g["items"]]
        g["rows"] = f"{min(rws)}–{max(rws)}" if len(rws) > 1 else str(rws[0])
        g["qty"] = sum(i["qty"] for i in g["items"])
        g["value"] = float(g["value"])
        out.append(g)
        if len(out) >= limit:
            break
    return out


def recent_entries(conn, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM local_purchase_entries ORDER BY created_at DESC LIMIT %s", (limit,)).fetchall()
    conn.commit()
    return [{"id": r["id"], "status": r["status"], "party": r["party"], "invoice_no": r["invoice_no"],
             "invoice_date": r["invoice_date"].isoformat(), "items": r["items"], "first_row": r["first_row"],
             "rows": r["rows"], "error": r["error"], "warning": r["warning"], "duplicate_invoice": r["duplicate_invoice"],
             "created_at": r["created_at"].astimezone().isoformat()} for r in rows]


def set_qty(conn, rid: int, qty: Any) -> None:
    try:
        q = Decimal(str(qty))
    except Exception:
        raise DashboardError("The quantity is not a number.") from None
    if not (0 < q <= MAX_QTY):
        raise DashboardError("The quantity must be more than 0.")
    if not conn.execute("UPDATE purchase_requests SET qty = %s, updated_at = now() WHERE id = %s AND status = 'open'",
                        (q, rid)).rowcount:
        raise DashboardError("Only an open item can be changed.")
    conn.commit()
