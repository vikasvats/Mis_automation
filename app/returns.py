"""Return Order + Replacement Order (Sales Order page; the user's design and answers of 2026-12-07).

Return: items of a punched order coming back from the client.
  * Find the order (order no. or PO, the Picklist's search), tick the items, the quantity and a reason.
  * Saved = "in transit": on the platform only, nothing is written to the sheets and the stock does not change.
  * "Received" (any staff, when the goods reach the store): one "In" row per item is appended to In/Out (Manual)1
    through the Local Purchase form's script (checked, under its lock, never over a filled cell):
    J (P.O. NUMBER) = RETURN-<order no.>, K = the client, N = the order's unit price. Only then does the stock go up.

Replacement: items sent to the client again for a punched order, free against the old order (no new order number,
nothing in Order_Log, so sales are not counted twice).
  * From an order (or a saved return, its items filled in): the SKU may be changed (the right part), the quantity too.
  * Saved = one "Out" row per item in In/Out (Manual)1 through the PICKLIST sheet's script, like a picklist:
    J = REPLACE-<order no.>, K = the client.

Rows with J starting RETURN / REPLAC are never a purchase or a sale (dashboard.not_a_supplier), and REPLACE- Out rows
never count as delivering an order (dashboard._order_lines): the replacement is shown on the order instead.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.dashboard import DashboardError, _n

RETURN_PREFIX = "RETURN-"
REPLACE_PREFIX = "REPLACE-"
REASONS = {"wrong_part": "Wrong part / SKU", "extra_qty": "Extra quantity sent", "damaged": "Damaged / defective",
           "cancelled": "Client cancelled / not needed", "other": "Other"}
MAX_ITEMS = 100
MAX_QTY = Decimal(100000)
BACK_DAYS = 60   # a Received / replacement date may be up to this many days ago (never in the future)
STATUS_TEXT = {"transit": "In transit", "receiving": "Being received", "received": "Received", "cancelled": "Cancelled"}


class ReturnError(DashboardError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def return_ref(order_number: str) -> str:
    return RETURN_PREFIX + order_number.strip().upper()


def replace_ref(order_number: str) -> str:
    return REPLACE_PREFIX + order_number.strip().upper()


def _rid(v: Any) -> str:
    try:
        return str(uuid.UUID(str(v)))
    except ValueError:
        raise ReturnError("Missing request id: reload the page.") from None


def _qty(v: Any, label: str) -> Decimal:
    try:
        q = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        raise ReturnError(f"{label}: the quantity is not a number.") from None
    if not q.is_finite() or q <= 0 or q > MAX_QTY:
        raise ReturnError(f"{label}: the quantity must be more than 0.")
    return q


def _price(v: Any, label: str) -> Decimal | None:
    if v is None or str(v).strip() == "":
        return None
    try:
        p = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        raise ReturnError(f"{label}: the unit price is not a number.") from None
    if not p.is_finite() or p < 0:
        raise ReturnError(f"{label}: the unit price can't be negative.")
    return p


def _day(v: Any, today: date, label: str) -> date:
    if not v:
        return today
    try:
        d = date.fromisoformat(str(v)[:10])
    except ValueError:
        raise ReturnError(f"{label} is not a date.") from None
    if d > today:
        raise ReturnError(f"{label} can't be in the future.")
    if d < today - timedelta(days=BACK_DAYS):
        raise ReturnError(f"{label} can't be more than {BACK_DAYS} days ago.")
    return d


def _text(v: Any, n: int) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def _key(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _order(conn, order_number: str) -> dict[str, Any]:
    from app.dashboard import picklist
    num = _text(order_number, 60)
    if not num:
        raise ReturnError("Give an order number.")
    try:
        return picklist(conn, num)
    except DashboardError as exc:
        raise ReturnError(str(exc), 404) from None


def _returned(conn, order_number: str, skip_id: int | None = None) -> dict[int, Decimal]:
    """Quantity already on a return (not cancelled) per Order_Log row of the order."""
    got: dict[int, Decimal] = {}
    for r in conn.execute("""SELECT id, items FROM order_returns WHERE upper(order_number) = upper(%s)
                             AND status <> 'cancelled'""", (order_number,)).fetchall():
        if r["id"] == skip_id:
            continue
        for it in r["items"]:
            if it.get("sheet_row") is not None:
                got[int(it["sheet_row"])] = got.get(int(it["sheet_row"]), Decimal(0)) + Decimal(str(it["qty"]))
    return got


# ---------------------------------------------------------------------------------------------------- outputs
def _f(v: Any) -> float | int | None:
    return None if v is None else _n(Decimal(str(v)))


def ret_out(r) -> dict[str, Any]:
    items = [{**it, "qty": _f(it["qty"]), "unit_price": _f(it.get("unit_price")),
              "reason_text": REASONS.get(it.get("reason", ""), it.get("reason", ""))} for it in r["items"]]
    return {"id": r["id"], "kind": "return", "order_number": r["order_number"], "customer": r["customer"],
            "po_number": r["po_number"], "ref": return_ref(r["order_number"]), "items": items, "note": r["note"],
            "transport": r["transport"], "lr_no": r["lr_no"],
            "status": r["status"], "status_text": STATUS_TEXT.get(r["status"], r["status"]),
            "created_by": r["created_by"], "created_at": r["created_at"].isoformat(),
            "received_date": r["received_date"].isoformat() if r["received_date"] else None,
            "received_by": r["received_by"], "received_at": r["received_at"].isoformat() if r["received_at"] else None,
            "sheet_party": r["sheet_party"], "first_row": r["first_row"], "rows": r["rows"], "warning": r["warning"],
            "error": r["error"],
            # "Received" sent but no answer (maybe written) / still being written right now (another click)
            "maybe_written": r["status"] == "receiving" and bool(r["receive_request_id"]) and r["error"] is not None,
            "in_progress": r["status"] == "receiving" and r["error"] is None,
            "cancelled_by": r["cancelled_by"], "cancel_note": r["cancel_note"],
            "value": _f(sum(Decimal(str(it["qty"])) * Decimal(str(it.get("unit_price") or 0)) for it in r["items"]))}


def rep_out(r) -> dict[str, Any]:
    items = [{**it, "qty": _f(it["qty"]), "unit_price": _f(it.get("unit_price"))} for it in r["items"]]
    return {"id": r["id"], "kind": "replacement", "order_number": r["order_number"], "customer": r["customer"],
            "po_number": r["po_number"], "ref": replace_ref(r["order_number"]), "return_id": r["return_id"],
            "items": items, "rep_date": r["rep_date"].isoformat(), "note": r["note"], "sheet_client": r["sheet_client"],
            "status": r["status"], "first_row": r["first_row"], "rows": r["rows"], "warning": r["warning"],
            "error": r["error"], "created_by": r["created_by"], "created_at": r["created_at"].isoformat(),
            "sent_at": r["sent_at"].isoformat() if r["sent_at"] else None,
            # not "sent", but the Out rows may be in In/Out: the sheet got it and gave no answer, or the save never
            # finished (still "sending"). Send again = the same request id (never written twice).
            "request_id": str(r["request_id"]),
            "maybe_written": r["status"] in ("failed", "sending")
            and (r["error"] is None or str(r["error"]).startswith("Could not reach"))}


# ---------------------------------------------------------------------------------------------------- the order
def order_view(conn, order_number: str) -> dict[str, Any]:
    """One punched order for a return / replacement: each item with ordered, sent and already returned (and how much
    can still be returned), plus the order's returns and replacements so far."""
    o = _order(conn, order_number)
    num = o["order_number"]
    back = _returned(conn, num)
    lines = []
    for ln in o["lines"]:
        returned = back.get(ln["sheet_row"], Decimal(0))
        ordered = Decimal(str(ln["ordered"] or 0))
        lines.append({k: ln[k] for k in ("sheet_row", "sku", "part_number", "description", "make", "unit_price", "ordered",
                                          "sent", "cancelled", "stock", "location")}
                     | {"returned": _n(returned), "can_return": _n(max(ordered - returned, Decimal(0)))})
    conn.commit()
    return {"order_number": num, "customer": o["customer"], "po_number": o["po_number"], "order_date": o["order_date"],
            "lines": lines, "returns": [ret_out(r) for r in conn.execute(
                "SELECT * FROM order_returns WHERE upper(order_number) = upper(%s) ORDER BY id DESC", (num,)).fetchall()],
            "replacements": [rep_out(r) for r in conn.execute(
                "SELECT * FROM order_replacements WHERE upper(order_number) = upper(%s) ORDER BY id DESC", (num,)).fetchall()],
            "reasons": REASONS}


# ---------------------------------------------------------------------------------------------------- returns
def save_return(conn, data: dict[str, Any], user: str) -> dict[str, Any]:
    """Save a return as "in transit" (nothing is written to the sheets). The same request_id twice = saved once."""
    rid = _rid(data.get("request_id"))
    old = conn.execute("SELECT * FROM order_returns WHERE request_id = %s", (rid,)).fetchone()
    conn.commit()
    if old:
        return {"status": "ok", "return": ret_out(old), "already": True}
    o = _order(conn, data.get("order_number"))
    num = o["order_number"]
    by_row = {ln["sheet_row"]: ln for ln in o["lines"]}
    raw = data.get("items") or []
    if not raw:
        raise ReturnError("Tick at least one item that is coming back.")
    if len(raw) > MAX_ITEMS:
        raise ReturnError(f"Too many items (max {MAX_ITEMS}).")
    conn.commit()
    with conn.transaction():   # two returns of one order saved at the same moment: one after the other (the limit holds)
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("order-return:" + num.upper(),))
        return _save_return_locked(conn, data, o, by_row, raw, rid, user)


def _save_return_locked(conn, data, o, by_row, raw, rid: str, user: str) -> dict[str, Any]:
    num = o["order_number"]
    old = conn.execute("SELECT * FROM order_returns WHERE request_id = %s", (rid,)).fetchone()
    if old:
        return {"status": "ok", "return": ret_out(old), "already": True}
    back, seen, items = _returned(conn, num), set(), []
    for it in raw:
        row = it.get("sheet_row")
        ln = by_row.get(row)
        if ln is None:
            raise ReturnError(f"Row {row} is not an item of {num} (Order_Log changed?): fetch the order again.")
        if row in seen:
            raise ReturnError(f"{ln['sku']} (Order_Log row {row}) is in this return twice.")
        seen.add(row)
        label = f"{ln['sku']}"
        if ln.get("cancelled"):
            raise ReturnError(f"{label}: this item was cancelled on the order, so nothing of it can come back.")
        q = _qty(it.get("qty"), label)
        left = Decimal(str(ln["ordered"] or 0)) - back.get(row, Decimal(0))
        if q > left:
            raise ReturnError(f"{label}: {_n(q)} is more than can come back ({_n(max(left, Decimal(0)))}: ordered "
                              f"{ln['ordered']}, already on a return {_n(back.get(row, Decimal(0)))}).")
        reason = str(it.get("reason") or "")
        if reason not in REASONS:
            raise ReturnError(f"{label}: choose the reason for the return.")
        note = _text(it.get("note"), 200)
        if reason == "other" and not note:
            raise ReturnError(f"{label}: write what the reason is (Other).")
        items.append({"sheet_row": row, "sku": ln["sku"].upper(), "part_number": ln["part_number"] or "",
                      "description": ln["description"] or "", "qty": str(q),
                      "unit_price": None if ln["unit_price"] is None else str(ln["unit_price"]), "reason": reason, "note": note})
    r = conn.execute("""INSERT INTO order_returns (order_number, customer, po_number, items, note, transport, lr_no,
                                                   request_id, created_by)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (request_id) DO NOTHING RETURNING *""",
                     (num, o["customer"] or "", o["po_number"] or "", json.dumps(items), _text(data.get("note"), 300),
                      _text(data.get("transport"), 100), _text(data.get("lr_no"), 60), rid, user)).fetchone()
    if r is None:   # the same request saved by another call (of another order) just now
        r = conn.execute("SELECT * FROM order_returns WHERE request_id = %s", (rid,)).fetchone()
        return {"status": "ok", "return": ret_out(r), "already": True}
    return {"status": "ok", "return": ret_out(r)}


def _party_in(parties: list[str], name: str) -> str | None:
    if name in parties:
        return name
    k = _key(name)
    return next((p for p in parties if _key(p) == k), None) if k else None


def receive_return(conn, sheet, return_id: int, data: dict[str, Any], user: str, today: date | None = None) -> dict[str, Any]:
    """The goods came back: append the In rows (RETURN-<order>) to In/Out (Manual)1 through the Local Purchase
    form's script. A retry after a lost answer uses the same request id: never written twice."""
    from app.local_purchase_sheet import LocalPurchaseSheetError
    today = today or date.today()
    r = conn.execute("SELECT * FROM order_returns WHERE id = %s", (return_id,)).fetchone()
    conn.commit()
    if not r:
        raise ReturnError("This return was not found.", 404)
    if r["status"] == "received":
        return {"status": "ok", "return": ret_out(r), "already": True}
    if r["status"] == "cancelled":
        raise ReturnError("This return was cancelled: it can't be received.")
    retry = r["status"] == "receiving" and r["receive_request_id"]
    if retry:   # the last try got no answer: the same rows again, with the same id, date and party
        rrid, day, party = str(r["receive_request_id"]), r["received_date"], r["sheet_party"]
    else:
        rrid = str(uuid.uuid4())
        day = _day(data.get("date"), today, "The date received")
        want = _text(data.get("party"), 200) or r["sheet_party"] or r["customer"]   # the name picked at a try before
        parties = sheet.parties()
        party = _party_in(parties, want)
        if not party:
            return {"status": "party_not_in_list", "party": want, "parties": parties}
    entry = {"party": party, "invoice_date": day.isoformat(), "invoice_no": return_ref(r["order_number"]),
             "items": [{"sku": it["sku"], "quantity": float(Decimal(str(it["qty"]))),
                        "unit_price": float(Decimal(str(it.get("unit_price") or 0)))} for it in r["items"]]}
    with conn.transaction():
        # two "Received" at the same moment: only one may write (the other gets "changed meanwhile")
        n = conn.execute("""UPDATE order_returns SET status = 'receiving', receive_request_id = %s, received_date = %s,
                            sheet_party = %s, error = NULL WHERE id = %s
                            AND (status = 'transit' OR (status = 'receiving' AND receive_request_id = %s))""",
                         (rrid, day, party, return_id, rrid if retry else None)).rowcount
    if not n:
        raise ReturnError("This return changed meanwhile: reload the list.", 409)
    try:
        ans = sheet.save(rrid, entry, confirm_duplicate=True)
    except LocalPurchaseSheetError as exc:
        conn.rollback()
        unknown = str(exc).startswith("Could not reach")   # sent, no answer: it may be in the sheet
        conn.execute("""UPDATE order_returns SET status = %s, receive_request_id = %s, error = %s WHERE id = %s""",
                     ("receiving" if unknown else "transit", rrid if unknown else None, str(exc)[:500], return_id))
        conn.commit()
        if unknown:
            raise ReturnError(f"No answer from the sheet: {exc}. The In rows may or may not be written. Press Received "
                              "again: it can't be written twice.", 502) from None
        raise ReturnError(f"Not received: {exc}. Nothing was written to In/Out.", 502) from None
    if ans.get("status") != "ok":   # e.g. duplicate_invoice (never asked: confirm_duplicate) - nothing written
        conn.execute("UPDATE order_returns SET status = 'transit', receive_request_id = NULL, error = %s WHERE id = %s",
                     (f"The sheet answered {ans.get('status')}", return_id))
        conn.commit()
        raise ReturnError(f"Not received: the sheet answered {ans.get('status')}. Nothing was written.", 502)
    r = conn.execute("""UPDATE order_returns SET status = 'received', received_by = %s, received_at = now(), first_row = %s,
                        rows = %s, warning = %s, error = NULL WHERE id = %s RETURNING *""",
                     (user, ans.get("first_row"), ans.get("rows"), ans.get("warning"), return_id)).fetchone()
    conn.commit()
    return {"status": "ok", "return": ret_out(r)}


def cancel_return(conn, return_id: int, note: str, user: str) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM order_returns WHERE id = %s", (return_id,)).fetchone()
    conn.commit()
    if not r:
        raise ReturnError("This return was not found.", 404)
    if r["status"] == "cancelled":
        return {"status": "ok", "return": ret_out(r), "already": True}
    if r["status"] == "received":
        raise ReturnError("This return was received (its In rows are in In/Out): it can't be cancelled here.")
    if r["status"] == "receiving":
        raise ReturnError("The last \"Received\" got no answer from the sheet: the In rows may be there. Press Received "
                          "again first (it can't be written twice), or check In/Out (Manual)1.")
    r = conn.execute("""UPDATE order_returns SET status = 'cancelled', cancelled_by = %s, cancelled_at = now(),
                        cancel_note = %s WHERE id = %s AND status = 'transit' RETURNING *""",
                     (user, _text(note, 200), return_id)).fetchone()
    conn.commit()
    if not r:
        raise ReturnError("This return changed meanwhile: reload the list.", 409)
    return {"status": "ok", "return": ret_out(r)}


def list_returns(conn, status: str = "", q: str = "", limit: int = 100) -> list[dict[str, Any]]:
    where, args = [], []
    if status in STATUS_TEXT:
        where.append("status = %s" if status != "transit" else "status IN ('transit', 'receiving')")
        if status != "transit":
            args.append(status)
    if q.strip():
        where.append("(order_number ILIKE %s OR po_number ILIKE %s OR customer ILIKE %s OR items::text ILIKE %s"
                     " OR transport ILIKE %s OR lr_no ILIKE %s OR note ILIKE %s)")
        args += [f"%{q.strip()}%"] * 7
    rows = conn.execute(f"""SELECT * FROM order_returns {"WHERE " + " AND ".join(where) if where else ""}
                            ORDER BY (status IN ('transit', 'receiving')) DESC, id DESC LIMIT %s""",
                        (*args, max(1, min(limit, 300)))).fetchall()
    # replacements already sent for each return (so a second one is never sent by mistake)
    sent = {r["return_id"]: r["n"] for r in conn.execute(
        """SELECT return_id, count(*) AS n FROM order_replacements WHERE status = 'sent' AND return_id = ANY(%s)
           GROUP BY return_id""", ([r["id"] for r in rows],)).fetchall()}
    conn.commit()
    return [ret_out(r) | {"replacements_sent": sent.get(r["id"], 0)} for r in rows]


# ---------------------------------------------------------------------------------------------------- replacements
def _client(conn, sheet, order_number: str, customer: str, chosen: str) -> tuple[str, list[str] | None]:
    """The name for column K: the one chosen, else the one the order's picklists used, else Order_Log's client.
    (name, None) when column K takes any name or the name is in its list; ("", list) when it must be chosen."""
    from app.picklist_save import sheet_options
    opts = sheet_options(sheet)
    clients = opts.get("clients")
    last = conn.execute("""SELECT sheet_client FROM picklists WHERE upper(order_number) = upper(%s) AND status = 'sent'
                           AND sheet_client <> '' ORDER BY id DESC LIMIT 1""", (order_number,)).fetchone()
    conn.commit()
    want = chosen or (last["sheet_client"] if last else "") or customer
    if clients is None:
        return want, None
    hit = _party_in([str(c) for c in clients], want)
    return (hit, None) if hit else ("", [str(c) for c in clients])


def save_replacement(conn, sheet, data: dict[str, Any], user: str, today: date | None = None) -> dict[str, Any]:
    """Send a replacement: Out rows (REPLACE-<order>) in In/Out (Manual)1 through the PICKLIST sheet's script.
    The same request_id twice = written once."""
    today = today or date.today()
    rid = _rid(data.get("request_id"))
    old = conn.execute("SELECT * FROM order_replacements WHERE request_id = %s", (rid,)).fetchone()
    conn.commit()
    if old and old["status"] == "sent":
        return {"status": "ok", "replacement": rep_out(old), "already": True}
    o = _order(conn, data.get("order_number"))
    num = o["order_number"]
    ret_id = data.get("return_id")
    if ret_id is not None:
        rr = conn.execute("SELECT order_number FROM order_returns WHERE id = %s", (ret_id,)).fetchone()
        conn.commit()
        if not rr or rr["order_number"].upper() != num.upper():
            raise ReturnError("That return is not a return of this order.")
    raw = data.get("items") or []
    if not raw:
        raise ReturnError("Add at least one item to send.")
    if len(raw) > MAX_ITEMS:
        raise ReturnError(f"Too many items (max {MAX_ITEMS}).")
    skus = sorted({_text(it.get("sku"), 40).upper() for it in raw})
    known = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description FROM products
           WHERE is_active AND upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC""", (skus,)).fetchall()}
    conn.commit()
    items = []
    for it in raw:
        sku = _text(it.get("sku"), 40).upper()
        if not sku:
            raise ReturnError("Every item needs an SKU.")
        p = known.get(sku)
        if not p:
            raise ReturnError(f"{sku} is not in the ITEM LIST.")
        items.append({"sku": sku, "was_sku": _text(it.get("was_sku"), 40).upper(), "part_number": p["part_number"] or "",
                      "description": p["description"] or "", "qty": str(_qty(it.get("qty"), sku)),
                      "unit_price": (lambda v: None if v is None else str(v))(_price(it.get("unit_price"), sku)),
                      "note": _text(it.get("note"), 200)})
    day = _day(data.get("date"), today, "The date")
    if old and json.loads(json.dumps(old["items"])) != items:
        raise ReturnError("This replacement form was already used for other items and its save did not finish. Nothing "
                          "was sent now. Reload the page and save again (if the first one did reach the sheet, it shows "
                          "in the list below).", 409)
    client, clients = _client(conn, sheet, num, o["customer"] or "", _text(data.get("sheet_client"), 200))
    if not client:
        return {"status": "client_not_in_list", "client": _text(data.get("sheet_client"), 200) or o["customer"],
                "clients": clients}
    fields = (num, o["customer"] or "", o["po_number"] or "", ret_id, json.dumps(items), day,
              _text(data.get("note"), 300), client)
    with conn.transaction():
        if old:
            conn.execute("""UPDATE order_replacements SET order_number = %s, customer = %s, po_number = %s, return_id = %s,
                            items = %s, rep_date = %s, note = %s, sheet_client = %s, status = 'sending',
                            attempts = attempts + 1, updated_at = now() WHERE id = %s""", (*fields, old["id"]))
            pid = old["id"]
        else:
            got = conn.execute("""INSERT INTO order_replacements (order_number, customer, po_number, return_id, items,
                                  rep_date, note, sheet_client, status, request_id, attempts, created_by)
                                  VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'sending', %s, 1, %s)
                                  ON CONFLICT (request_id) DO NOTHING RETURNING id""", (*fields, rid, user)).fetchone()
            if got is None:
                raise ReturnError("This replacement is being sent right now (a second click): wait a moment, then look "
                                  "at the list below.", 409)
            pid = got["id"]
    pick = {"client": client, "po_number": replace_ref(num), "date": day.isoformat(),
            "items": [{"sku": it["sku"], "quantity": float(Decimal(it["qty"])),
                       "unit_price": None if it["unit_price"] is None else float(Decimal(it["unit_price"]))} for it in items]}
    try:
        ans = sheet.save_picklist(rid, pick)
    except Exception as exc:
        conn.rollback()
        conn.execute("UPDATE order_replacements SET status = 'failed', error = %s, updated_at = now() WHERE id = %s",
                     (str(exc)[:500], pid))
        conn.commit()
        raise ReturnError(f"Not sent: {exc}. Press Save again: it can't be written twice.", 502) from None
    if ans.get("status") == "client_not_in_list":   # the list changed since it was read: nothing was written
        from app.picklist_save import clear_options_cache
        conn.execute("UPDATE order_replacements SET status = 'failed', error = %s, updated_at = now() WHERE id = %s",
                     (f'"{client}" is not in the Client list of column K', pid))
        conn.commit()
        clear_options_cache()
        return {"status": "client_not_in_list", "client": client, "clients": [str(c) for c in ans.get("clients") or []]}
    r = conn.execute("""UPDATE order_replacements SET status = 'sent', first_row = %s, rows = %s, warning = %s, error = NULL,
                        sent_at = now(), updated_at = now() WHERE id = %s RETURNING *""",
                     (ans.get("first_row"), ans.get("rows"), ans.get("warning"), pid)).fetchone()
    conn.commit()
    return {"status": "ok", "replacement": rep_out(r)}


def list_replacements(conn, q: str = "", limit: int = 100) -> list[dict[str, Any]]:
    where, args = "", []
    if q.strip():
        where = "WHERE order_number ILIKE %s OR po_number ILIKE %s OR customer ILIKE %s OR items::text ILIKE %s"
        args = [f"%{q.strip()}%"] * 4
    rows = conn.execute(f"SELECT * FROM order_replacements {where} ORDER BY id DESC LIMIT %s",
                        (*args, max(1, min(limit, 300)))).fetchall()
    conn.commit()
    return [rep_out(r) for r in rows]


def by_order(conn, orders: list[str]) -> dict[str, dict[str, int]]:
    """Per order: returns (all / still in transit) and replacements sent, for the order lists."""
    out: dict[str, dict[str, int]] = {}
    keys = [o.upper() for o in orders if o]
    if not keys:
        return out
    for r in conn.execute("""SELECT upper(order_number) AS o, count(*) FILTER (WHERE status <> 'cancelled') AS returns,
                                    count(*) FILTER (WHERE status IN ('transit', 'receiving')) AS transit
                             FROM order_returns WHERE upper(order_number) = ANY(%s) GROUP BY 1""", (keys,)).fetchall():
        out.setdefault(r["o"], {})["returns"], out[r["o"]]["transit"] = r["returns"], r["transit"]
    for r in conn.execute("""SELECT upper(order_number) AS o, count(*) AS n FROM order_replacements
                             WHERE status = 'sent' AND upper(order_number) = ANY(%s) GROUP BY 1""", (keys,)).fetchall():
        out.setdefault(r["o"], {})["replacements"] = r["n"]
    conn.commit()
    return out
