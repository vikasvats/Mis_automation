"""Punch Order: check an order, save it in PostgreSQL, then add it to Order_Log.

Order of work, so nothing is ever lost or written twice:
  1. check everything (client from the sheet's list, every item from the item list with a SKU, ...)
  2. save the order here (status 'pending'); request_id is unique, so a double-click saves it once
  3. claim it ('sending'), so two clicks can't send it at the same time
  4. send it to the sheet's Apps Script, which numbers it and appends the rows under a lock
  5. 'sent' with the AEE/ORD number, or 'failed' with the reason (Retry is safe: the script
     remembers request_id and answers with the first result instead of adding rows again)
"""

from __future__ import annotations

import re
import threading
import time
from datetime import date
from decimal import Decimal
from typing import Any

from app.order_sheet import OrderSheet, OrderSheetError, OrderSheetRefused

MAX_LINES = 200
MAX_QTY = Decimal("1000000")
MAX_PRICE = Decimal("1000000000")
DEFAULT_ENQUIRY = "AEE/ENQ/NA"
ORDER_NUMBER = re.compile(r"AEE/ORD/\d+")
CLIENTS_TTL_SECONDS = 600


class OrderError(Exception):
    def __init__(self, message: str, status_code: int = 422, problems: list[str] | None = None, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.problems = problems or []
        self.code = code  # e.g. "request_reused": the page then makes a new request id


# ---------- client list (from the sheet's Client Name dropdown), cached ----------
_clients: dict[str, Any] = {"names": None, "at": 0.0}
_clients_lock = threading.Lock()


def client_names(sheet: OrderSheet, refresh: bool = False) -> dict[str, Any]:
    """{"clients": [...], "stale": bool}. If the sheet can't be reached, the last list is used."""
    with _clients_lock:
        names, at = _clients["names"], _clients["at"]
    if names is not None and not refresh and time.monotonic() - at < CLIENTS_TTL_SECONDS:
        return {"clients": names, "stale": False}
    try:
        fresh = sheet.clients()
    except OrderSheetError:
        if names is not None:
            return {"clients": names, "stale": True}
        raise
    seen: set[str] = set()
    clean = []
    for n in fresh:
        n = " ".join(str(n).split())
        if n and n.lower() not in seen:
            seen.add(n.lower())
            clean.append(n)
    with _clients_lock:
        _clients.update(names=clean, at=time.monotonic())
    return {"clients": clean, "stale": False}


def clear_client_cache() -> None:
    with _clients_lock:
        _clients.update(names=None, at=0.0)


CLIENT_MAX_LEN = 120


def client_key(name: str) -> str:
    """The same client written a little differently ("ABC Pvt. Ltd" / "abc pvt ltd"): letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def add_client(sheet: OrderSheet, name: str) -> dict[str, Any]:
    """A NEW client typed in Punch Order: appended to the client list of the sheet (only on the user's click).
    If the list already has it (ignoring capitals / spaces / dots) nothing is written and that spelling is used.
    {"name": <as in the list>, "added": bool, "clients": [...]}"""
    name = " ".join(str(name or "").split())
    if not name:
        raise OrderError("Type the client name.")
    if len(name) > CLIENT_MAX_LEN:
        raise OrderError(f"The client name is too long (max {CLIENT_MAX_LEN} characters).")
    if name[0] in "=+-@":
        raise OrderError("A client name can't start with = + - or @.")
    if not client_key(name):
        raise OrderError("The client name needs letters or digits.")
    known = client_names(sheet, refresh=True)["clients"]
    same = next((c for c in known if client_key(c) == client_key(name)), None)
    if same:
        return {"name": same, "added": False, "clients": known}
    try:
        res = sheet.add_client(name)
    except OrderSheetError as exc:
        raise OrderError(f"The client was NOT added: {exc}", status_code=502) from None
    clear_client_cache()
    fresh = client_names(sheet, refresh=True)["clients"]
    return {"name": res.get("name") or name, "added": bool(res.get("added")), "clients": fresh}


# ---------- checks ----------
def _text(value: Any, label: str, max_len: int, problems: list[str]) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        problems.append(f"{label} is required.")
    elif len(text) > max_len:
        problems.append(f"{label} is too long (max {max_len} characters).")
    return text


def _decimals(value: Decimal) -> int:
    exp = value.normalize().as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


def _amount(value: Any, label: str, problems: list[str], *, positive: bool, max_value: Decimal,
            max_decimals: int) -> Decimal | None:
    if value is None or value == "":
        problems.append(f"{label} is required.")
        return None
    try:
        d = Decimal(str(value))
    except Exception:
        problems.append(f"{label} must be a number.")
        return None
    if not d.is_finite():
        problems.append(f"{label} must be a number.")
    elif positive and d <= 0:
        problems.append(f"{label} must be more than 0.")
    elif not positive and d < 0:
        problems.append(f"{label} can't be negative.")
    elif d > max_value:
        problems.append(f"{label} is too large.")
    elif _decimals(d) > max_decimals:
        problems.append(f"{label} can have at most {max_decimals} decimals.")
    else:
        return d
    return None


def validate(conn, data: dict[str, Any], clients: list[str], today: date | None = None) -> tuple[dict, list[dict]]:
    """Check an order. Returns (header, lines) ready to save; raises OrderError listing every problem."""
    today = today or date.today()
    problems: list[str] = []

    customer = _text(data.get("customer"), "Client Name", 200, problems)
    if customer:
        by_lower = {c.lower(): c for c in clients}
        # the same way as the page: capitals, spaces and dots don't count ("abc pvt. ltd" = "ABC PVT LTD"); one match only
        by_key = [c for c in clients if client_key(c) == client_key(customer)]
        if customer.lower() in by_lower:
            customer = by_lower[customer.lower()]  # exactly as written in the sheet's list
        elif len(by_key) == 1:
            customer = by_key[0]
        else:
            problems.append(f'Client "{customer}" is not in the Client Name list of the sheet. Pick one from the list.')
    po_number = _text(data.get("po_number"), "PO Number", 60, problems)
    enquiry = _text(data.get("enquiry_number") or DEFAULT_ENQUIRY, "Enquiry Number", 60, problems)

    order_date, po_date = data.get("order_date"), data.get("po_date")
    if not isinstance(order_date, date):
        problems.append("Order Date is required.")
    elif order_date > today:
        problems.append("Order Date can't be in the future.")
    if not isinstance(po_date, date):
        problems.append("PO Date is required.")
    elif isinstance(order_date, date) and po_date > order_date:
        problems.append("PO Date can't be after the Order Date.")
    for d, label in ((order_date, "Order Date"), (po_date, "PO Date")):
        if isinstance(d, date) and d.year < 2000:
            problems.append(f"{label} looks wrong ({d.isoformat()}).")

    raw_lines = data.get("lines") or []
    if not raw_lines:
        problems.append("Add at least one item.")
    elif len(raw_lines) > MAX_LINES:
        problems.append(f"Too many items ({len(raw_lines)}); at most {MAX_LINES} per order.")
        raw_lines = []

    ids = [ln.get("product_id") for ln in raw_lines if isinstance(ln.get("product_id"), int)]
    products = {}
    if ids:
        rows = conn.execute(
            """SELECT id, sku, part_number, description, coalesce(extra->>'MAKE', '') AS make
               FROM products WHERE id = ANY(%s) AND is_active""", (ids,)).fetchall()
        products = {r["id"]: r for r in rows}

    lines: list[dict] = []
    for i, ln in enumerate(raw_lines, start=1):
        pid = ln.get("product_id")
        p = products.get(pid) if isinstance(pid, int) else None
        if p is None:
            problems.append(f"Item {i}: pick a product from your item list.")
            continue
        sku = (p["sku"] or "").strip()
        if not sku:
            problems.append(f"Item {i}: {p['part_number']} has no SKU code in your item list.")
            continue
        # The same product may be on several lines (e.g. two prices or two deliveries on one PO).
        received = _amount(ln.get("received_qty"), f"Item {i} ({sku}): Order Received Qty", problems,
                           positive=True, max_value=MAX_QTY, max_decimals=3)
        quoted_raw = ln.get("quoted_qty")
        quoted = received if quoted_raw in (None, "") else _amount(
            quoted_raw, f"Item {i} ({sku}): Quoted Qty", problems, positive=True, max_value=MAX_QTY, max_decimals=3)
        price = _amount(ln.get("unit_price"), f"Item {i} ({sku}): Unit Price", problems,
                        positive=False, max_value=MAX_PRICE, max_decimals=2)
        lines.append({"line_no": i, "product_id": pid, "sku": sku, "part_number": p["part_number"],
                      "description": (p["description"] or "").strip(), "make": (p["make"] or "").strip(),
                      "quoted_qty": quoted, "received_qty": received, "unit_price": price})

    if problems:
        raise OrderError("Please fix: " + " ".join(problems), 422, problems)
    source = " ".join(str(data.get("source") or "").split())[:100] or None
    header = {"customer": customer, "po_number": po_number, "po_date": po_date, "order_date": order_date,
              "enquiry_number": enquiry, "source": source}
    return header, lines


# ---------- save, send, read ----------
def create_and_send(conn, sheet: OrderSheet, data: dict[str, Any], clients: list[str]) -> dict[str, Any]:
    """Check and save the order, then send it. The same request_id twice = the same order once."""
    header, lines = validate(conn, data, clients)
    try:
        row = conn.execute(
            """INSERT INTO orders (request_id, order_date, customer, po_number, po_date, enquiry_number, source, quote_id)
               VALUES (%(request_id)s, %(order_date)s, %(customer)s, %(po_number)s, %(po_date)s,
                       %(enquiry_number)s, %(source)s, %(quote_id)s)
               ON CONFLICT (request_id) DO NOTHING RETURNING id""",
            {**header, "request_id": data["request_id"], "quote_id": data.get("quote_id")}).fetchone()
        if row:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO order_lines (order_id, line_no, product_id, sku, part_number, description, make,
                                                quoted_qty, received_qty, unit_price)
                       VALUES (%(order_id)s, %(line_no)s, %(product_id)s, %(sku)s, %(part_number)s, %(description)s,
                               %(make)s, %(quoted_qty)s, %(received_qty)s, %(unit_price)s)""",
                    [{**ln, "order_id": row["id"]} for ln in lines])
        else:
            row = conn.execute("SELECT id FROM orders WHERE request_id = %s", (data["request_id"],)).fetchone()
            # The same id again is a double click or a retry: the SAME order. Different content means the form
            # was reused (a second browser tab restored the same draft): never answer with the other order.
            if not _same_order(get_order(conn, row["id"]), header, lines):
                old = get_order(conn, row["id"])
                conn.rollback()
                raise OrderError(
                    f"This form was already used for {old['order_number'] or 'another order'} (PO {old['po_number']}), "
                    "probably in another tab or window. Nothing was punched. If this is a different order, press "
                    "PUNCH ORDER again: it will be punched as a new order.", 409, code="request_reused")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return send(conn, sheet, row["id"], bool(data.get("confirm_duplicate_po")))


def _same_order(old: dict[str, Any], header: dict[str, Any], lines: list[dict]) -> bool:
    if any(old[k] != header[k] for k in ("customer", "po_number", "po_date", "order_date", "enquiry_number")):
        return False
    key = lambda ln: (ln["product_id"], ln["quoted_qty"], ln["received_qty"], ln["unit_price"])  # noqa: E731
    return [key(ln) for ln in old["lines"]] == [key(ln) for ln in lines]


def _num(d: Decimal) -> int | float:
    return int(d) if d == d.to_integral_value() else float(d)


def _sheet_order(order: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_date": order["order_date"].isoformat(),
        "customer": order["customer"],
        "po_number": order["po_number"],
        "po_date": order["po_date"].isoformat(),
        "enquiry_number": order["enquiry_number"],
        "items": [{"description": ln["description"], "sku": ln["sku"], "part_no": ln["part_number"],
                   "make": ln["make"], "quoted_qty": _num(ln["quoted_qty"]),
                   "received_qty": _num(ln["received_qty"]), "unit_price": _num(ln["unit_price"])}
                  for ln in order["lines"]],
    }


def _finish(conn, order_id: int, **fields) -> None:
    sets = ", ".join(f"{k} = %({k})s" for k in fields)
    conn.execute(f"UPDATE orders SET {sets}, updated_at = now() WHERE id = %(id)s", {**fields, "id": order_id})
    conn.commit()


def send(conn, sheet: OrderSheet, order_id: int, confirm_duplicate_po: bool = False) -> dict[str, Any]:
    """Send a saved order to Order_Log (first time or Retry). Returns the order with its new status."""
    claimed = conn.execute(
        """UPDATE orders SET status = 'sending', attempts = attempts + 1, updated_at = now()
           WHERE id = %s AND (status IN ('pending', 'failed')
                              OR (status = 'sending' AND updated_at < now() - interval '3 minutes'))
           RETURNING id""", (order_id,)).fetchone()
    conn.commit()
    order = get_order(conn, order_id)
    if not claimed:
        if order["status"] == "sending":
            raise OrderError("This order is being sent right now. Wait a moment, then refresh.", 409)
        if order["status"] == "cancelled":
            raise OrderError("This order was cancelled.", 409)
        return order  # already sent

    try:
        answer = sheet.punch(str(order["request_id"]), _sheet_order(order), confirm_duplicate_po)
    except OrderSheetRefused as exc:
        # the script refused it: nothing was added, so the form may be corrected and punched as a new order
        _finish(conn, order_id, status="failed", error=f"{REFUSED}{exc}", duplicate_po=False)
        return get_order(conn, order_id)
    except OrderSheetError as exc:
        _finish(conn, order_id, status="failed", error=str(exc), duplicate_po=False)
        return get_order(conn, order_id)
    except Exception as exc:
        _finish(conn, order_id, status="failed", error=f"Unexpected error: {exc}", duplicate_po=False)
        raise

    if answer.get("status") == "duplicate_po":
        numbers = [str(n) for n in answer.get("order_numbers") or []]
        _finish(conn, order_id, status="failed", duplicate_po=True,
                error=f"PO {order['po_number']} is already in Order_Log as {', '.join(numbers) or 'another order'}.")
    elif answer.get("status") == "ok":
        number = str(answer.get("order_number") or "")
        warnings = [str(answer["warning"])] if answer.get("warning") else []
        if not ORDER_NUMBER.fullmatch(number):
            warnings.append(f"The sheet gave an unexpected order number ({number or 'none'}). Check Order_Log.")
        if answer.get("rows") != len(order["lines"]):
            warnings.append(f"The sheet reports {answer.get('rows')} rows for {len(order['lines'])} items. Check Order_Log.")
        first_row = answer.get("first_row")
        _finish(conn, order_id, status="sent", order_number=number or None, error=None, duplicate_po=False,
                sheet_first_row=first_row if isinstance(first_row, int) else None,
                warning=" ".join(warnings) or None, sent_at=_now(conn))
    else:
        _finish(conn, order_id, status="failed", duplicate_po=False,
                error="The Order sheet script gave an unexpected answer. Retry, or check the script.")
    return get_order(conn, order_id)


def _now(conn):
    return conn.execute("SELECT now() AS t").fetchone()["t"]


REFUSED = "The sheet refused it (nothing was added): "


def cancel(conn, order_id: int) -> dict[str, Any]:
    """Cancel an order the sheet stopped as a duplicate PO, or refused (its script's checks: nothing was written), so
    the form can be corrected and punched as a new order. A failure without a clear answer may already be in the
    sheet: only Retry."""
    row = conn.execute(
        """UPDATE orders SET status = 'cancelled', updated_at = now()
           WHERE id = %s AND status = 'failed' AND (duplicate_po OR error LIKE %s) RETURNING id""",
        (order_id, REFUSED + "%")).fetchone()
    conn.commit()
    if not row:
        get_order(conn, order_id)  # 404 if it doesn't exist
        raise OrderError("Only an order the sheet refused (or stopped as a duplicate PO) can be cancelled. Others may "
                         "already be in the sheet: use Retry.", 409)
    return get_order(conn, order_id)


REMOVED_NOTE = "Deleted from Order_Log"


def _order_no(number: str | None) -> int | None:
    m = re.search(r"(\d+)\s*$", number or "")
    return int(m.group(1)) if m else None


def mark_removed(conn, order_id: int, read_order_log, reenter: bool = True) -> dict[str, Any]:
    """The user deleted a sent order's rows from Order_Log by hand: to punch it again corrected (reenter), or
    because it was punched by mistake (e.g. the same PO was already in the sheet as an older order).
    Order_Log is read again first (read_order_log(conn)); only when the order is really gone is it marked here
    as deleted, so it can never be in the sheet twice. Still there = its number, or the same client + PO under
    a number that is not an OLDER order (the sheet renumbered it). An older order with the same PO (lower
    number, higher up in the sheet) is a different order and is kept. The platform never edits sheet rows."""
    order = get_order(conn, order_id)
    if order["status"] == "cancelled" and (order["warning"] or "").startswith(REMOVED_NOTE):
        return order  # already checked: just open it again
    if order["status"] != "sent" or not order["order_number"]:
        raise OrderError("Only an order that was punched to Order_Log can be re-entered or removed.", 409)
    read_order_log(conn)
    # Its number counts only with the same client or PO: after a delete the sheet gives the number to the NEXT
    # order (688 deleted -> the next punch is 688 again, another client): that is not this order.
    found = conn.execute(
        """SELECT order_number, min(sheet_row) AS first_row, max(sheet_row) AS last_row, count(*) AS n
           FROM order_log_lines
           WHERE (upper(order_number) = upper(%(num)s)
                  AND (upper(trim(po_number)) = upper(trim(%(po)s)) OR upper(trim(customer)) = upper(trim(%(cust)s))))
              OR (upper(trim(po_number)) = upper(trim(%(po)s)) AND upper(trim(customer)) = upper(trim(%(cust)s)))
           GROUP BY order_number ORDER BY min(sheet_row)""",
        {"num": order["order_number"], "po": order["po_number"], "cust": order["customer"]}).fetchall()
    mine, first = _order_no(order["order_number"]), order["sheet_first_row"]

    def older(r) -> bool:  # an order that was in the sheet before this one: a different order
        n = _order_no(r["order_number"])
        return (r["order_number"] or "").upper() != order["order_number"].upper() and n is not None and mine is not None \
            and n < mine and (first is None or r["first_row"] < first)
    still = [r for r in found if not older(r)]
    kept = [r["order_number"] for r in found if older(r)]
    if still:
        where = "; ".join(f"{r['order_number'] or '(no number)'}: row {r['first_row']}" +
                          (f"–{r['last_row']}" if r["last_row"] != r["first_row"] else "") for r in still)
        raise OrderError(
            f"{order['order_number']} (PO {order['po_number']}) is still in Order_Log ({where}). Delete those rows in the "
            "sheet first, then press this button again. Nothing was changed.", 409, code="still_in_sheet")
    when = conn.execute("SELECT to_char(now() AT TIME ZONE 'Asia/Kolkata', 'DD/MM/YYYY HH24:MI') AS t").fetchone()["t"]
    why = "re-entered with Edit & punch again" if reenter else "punched by mistake, removed"
    also = f" The same PO stays in Order_Log as {', '.join(kept)} (an older order)." if kept else ""
    conn.execute("""UPDATE orders SET status = 'cancelled', updated_at = now(), warning = %s WHERE id = %s""",
                 (f"{REMOVED_NOTE} (checked {when}): {why}.{also}", order_id))
    conn.commit()
    return get_order(conn, order_id)


def get_order(conn, order_id: int) -> dict[str, Any]:
    order = conn.execute("SELECT * FROM orders WHERE id = %s", (order_id,)).fetchone()
    if not order:
        raise OrderError("Order not found.", 404)
    order["lines"] = conn.execute(
        """SELECT line_no, product_id, sku, part_number, description, make, quoted_qty, received_qty, unit_price
           FROM order_lines WHERE order_id = %s ORDER BY line_no""", (order_id,)).fetchall()
    order["total"] = sum((ln["received_qty"] * ln["unit_price"] for ln in order["lines"]), Decimal(0))
    return order


def recent(conn, limit: int = 20) -> list[dict[str, Any]]:
    """The newest orders punched from here. log_cancelled: every item of it is cancelled in Order_Log (with why)."""
    rows = conn.execute(
        """SELECT o.id, o.status, o.order_number, o.customer, o.po_number, o.po_date, o.order_date,
                  o.duplicate_po, o.error, o.warning, o.created_at, o.sent_at,
                  count(l.id) AS items, coalesce(sum(l.received_qty * l.unit_price), 0) AS total
           FROM orders o LEFT JOIN order_lines l ON l.order_id = o.id
           WHERE NOT o.is_test                      -- demo / test orders are kept but not listed
           GROUP BY o.id ORDER BY o.created_at DESC, o.id DESC LIMIT %s""", (limit,)).fetchall()
    nums = [r["order_number"] for r in rows if r["order_number"]]
    cx = {r["n"]: r for r in conn.execute(
        """SELECT upper(order_number) AS n, bool_and(status ~* '^ *CANCEL') AS all_cx, min(status) AS why
           FROM order_log_lines WHERE upper(order_number) = ANY(%s) GROUP BY 1""", ([n.upper() for n in nums],)).fetchall()} if nums else {}
    conn.commit()
    for r in rows:
        c = cx.get((r["order_number"] or "").upper())
        r["log_cancelled"] = bool(c and c["all_cx"])
        r["cancel_reason"] = c["why"].split(" · ", 1)[1] if r["log_cancelled"] and " · " in (c["why"] or "") else ""
    return rows
