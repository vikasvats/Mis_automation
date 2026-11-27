"""Import Stock Entry: check a supplier invoice, save it in PostgreSQL, then add it to IMPORT IN.

Same order of work as Punch Order, so nothing is lost or written twice:
  1. check everything (party from the form's dropdown, every item from the item list with a SKU, ...)
  2. save here ('pending'); request_id is unique, so a double-click saves it once
  3. claim it ('sending'), so two clicks can't send it at the same time
  4. send it to the Import form's Apps Script: rows appended to IMPORT IN, then the location tab
  5. 'sent' (location tab name, or location_error if only the tab failed), or 'failed' with the reason.
     Retry is safe: the script remembers request_id; if only the tab failed, a retry makes just the tab.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import date
from decimal import Decimal
from typing import Any

from app.config import get_settings
from app.import_sheet import ImportSheet, ImportSheetError
from app.orders import _amount, _num, _text

MAX_LINES = 100            # the form has room for about 100 item rows
MAX_QTY = Decimal("1000000")
MAX_PRICE = Decimal("100000000")
MAX_WEIGHT = Decimal("1000000")
OPTIONS_TTL_SECONDS = 600


class ImportError_(Exception):
    def __init__(self, message: str, status_code: int = 422, problems: list[str] | None = None, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.problems = problems or []
        self.code = code  # e.g. "request_reused": the page then makes a new request id


# ---------- party / currency lists (from the form's dropdowns), cached ----------
_options: dict[str, Any] = {"value": None, "at": 0.0}
_options_lock = threading.Lock()


def options(sheet: ImportSheet, refresh: bool = False) -> dict[str, Any]:
    """{"parties": [...], "currencies": [...], "stale": bool}. Parties come from the form's dropdown (if the
    form can't be reached, the last list is used); currencies are the fixed list IMPORT_CURRENCIES."""
    currencies = list(get_settings().import_currencies)
    with _options_lock:
        value, at = _options["value"], _options["at"]
    if value is not None and not refresh and time.monotonic() - at < OPTIONS_TTL_SECONDS:
        return {**value, "currencies": currencies, "stale": False}
    try:
        fresh = sheet.options()
    except ImportSheetError:
        if value is not None:
            return {**value, "currencies": currencies, "stale": True}
        raise

    def clean(names):
        seen, out = set(), []
        for n in names:
            n = " ".join(str(n).split())
            if n and n.lower() not in seen:
                seen.add(n.lower())
                out.append(n)
        return out

    value = {"parties": clean(fresh["parties"]), "features": list(fresh.get("features") or [])}
    with _options_lock:
        _options.update(value=value, at=time.monotonic())
    return {**value, "currencies": currencies, "stale": False}


def clear_options_cache() -> None:
    with _options_lock:
        _options.update(value=None, at=0.0)


# ---------- "Record weight", remembered per party ----------
def _party_key(name: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (name or "").upper())


def weight_defaults(conn, parties: list[str]) -> dict[str, bool]:
    """Should "Record weight" start ticked for each party? A party's own last choice wins; otherwise the
    starting list, where an entry may be the start of the name ("MTW" -> "MTW WEAR PARTS (SUZHOU) CO LTD")."""
    rows = conn.execute("SELECT party, record_weight, is_prefix FROM party_settings").fetchall()
    exact = {_party_key(r["party"]): r["record_weight"] for r in rows if not r["is_prefix"]}
    prefixes = sorted(((_party_key(r["party"]), r["record_weight"]) for r in rows if r["is_prefix"]),
                      key=lambda x: -len(x[0]))
    out = {}
    for p in parties:
        k = _party_key(p)
        if k in exact:
            out[p] = exact[k]
        else:
            out[p] = next((w for pk, w in prefixes if pk and k.startswith(pk)), False)
    return out


def last_weights(conn, product_ids: list[int]) -> dict[int, dict[str, Any]]:
    """The latest known weight (kg, per piece) of each product: from the import history (last year's register and
    IMPORT IN) and from entries saved here. {product_id: {"weight", "date", "invoice_no", "supplier", "source"}}."""
    ids = sorted({i for i in product_ids if isinstance(i, int)})[:500]
    if not ids:
        return {}
    rows = conn.execute(
        """WITH w AS (
             SELECT product_id, weight_kg AS weight, coalesce(received_date, invoice_date) AS d, invoice_no, supplier,
                    source, loaded_at AS at
             FROM import_history WHERE product_id = ANY(%(ids)s) AND weight_kg IS NOT NULL
             UNION ALL
             SELECT l.product_id, l.weight, l.received_date, e.invoice_no, e.party, 'Import Stock Entry', e.sent_at
             FROM import_lines l JOIN import_entries e ON e.id = l.entry_id
             WHERE l.product_id = ANY(%(ids)s) AND l.weight IS NOT NULL AND e.status = 'sent' AND NOT e.is_test)
           SELECT DISTINCT ON (product_id) product_id, weight, d, invoice_no, supplier, source
           FROM w ORDER BY product_id, d DESC NULLS LAST, at DESC""", {"ids": ids}).fetchall()
    # 7.000 -> "7", 0.400 -> "0.4", 100.000 -> "100" (format "f": never "1E+2")
    return {r["product_id"]: {"weight": format(r["weight"].normalize(), "f"),
                              "date": r["d"].isoformat() if r["d"] else None, "invoice_no": r["invoice_no"],
                              "supplier": r["supplier"], "source": r["source"]} for r in rows}


def weight_rules(conn) -> list[dict[str, Any]]:
    """The weight list for the page, so a typed party that isn't in the form's dropdown yet also gets its tick:
    [{"key": "MTW", "on": true, "prefix": true}, ...] (key = letters and digits only, upper case)."""
    rows = conn.execute("SELECT party, record_weight, is_prefix FROM party_settings").fetchall()
    return [{"key": _party_key(r["party"]), "on": r["record_weight"], "prefix": r["is_prefix"]} for r in rows]


def remember_weight(conn, party: str, record_weight: bool) -> None:
    """The party's last choice, used next time (saved only when an entry is really saved)."""
    conn.execute(
        """INSERT INTO party_settings (party, record_weight, is_prefix) VALUES (%s, %s, false)
           ON CONFLICT (party) DO UPDATE SET record_weight = EXCLUDED.record_weight, is_prefix = false, updated_at = now()""",
        (party, bool(record_weight)))
    conn.commit()


# ---------- checks ----------
def validate(conn, data: dict[str, Any], opts: dict[str, list[str]], today: date | None = None) -> tuple[dict, list[dict]]:
    """Check an invoice. Returns (header, lines) ready to save; raises ImportError_ listing every problem."""
    today = today or date.today()
    problems: list[str] = []

    party = _text(data.get("party"), "Client / Party Name", 200, problems)
    if party:
        by_lower = {p.lower(): p for p in opts["parties"]}
        if party.lower() in by_lower:
            party = by_lower[party.lower()]  # exactly as written in the form's list
        else:
            problems.append(f'Party "{party}" is not in the Party list of the Import form. Pick one from the list.')
    invoice_no = _text(data.get("invoice_no"), "Invoice No.", 80, problems)
    eway = _text(data.get("eway_bill"), "E-Way Bill No. (type N/A if there is none)", 60, problems)

    invoice_date = data.get("invoice_date")
    if not isinstance(invoice_date, date):
        problems.append("Invoice Date is required.")
    elif invoice_date > today:
        problems.append("Invoice Date can't be in the future.")
    elif invoice_date.year < 2000:
        problems.append(f"Invoice Date looks wrong ({invoice_date.isoformat()}).")

    raw_lines = data.get("lines") or []
    if not raw_lines:
        problems.append("Add at least one item.")
    elif len(raw_lines) > MAX_LINES:
        problems.append(f"Too many items ({len(raw_lines)}); at most {MAX_LINES} per invoice.")
        raw_lines = []

    ids = [ln.get("product_id") for ln in raw_lines if isinstance(ln.get("product_id"), int)]
    products = {}
    if ids:
        rows = conn.execute(
            """SELECT id, sku, part_number, description, coalesce(extra->>'MAKE', '') AS make,
                      coalesce(extra->>'REPL. NO.', '') AS repl_no, coalesce(extra->>'LOCATION', '') AS location
               FROM products WHERE id = ANY(%s) AND is_active""", (ids,)).fetchall()
        products = {r["id"]: r for r in rows}
    currencies = {c.upper() for c in opts["currencies"]}
    record_weight = bool(data.get("record_weight"))
    if record_weight and "weight" not in (opts.get("features") or []):
        # an older ImportApi.gs would silently skip column S
        problems.append("The Import form's script can't save weights yet: publish the new version of ImportApi.gs "
                        "(Deploy → Manage deployments → Edit → New version), then press Reload list.")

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
        label = f"Item {i} ({sku})"
        received = ln.get("received_date")
        if not isinstance(received, date):
            problems.append(f"{label}: Date is required.")
        elif received > today:
            problems.append(f"{label}: Date can't be in the future.")
        elif isinstance(invoice_date, date) and received < invoice_date:
            problems.append(f"{label}: Date ({received.isoformat()}) is before the Invoice Date.")
        qty = _amount(ln.get("quantity"), f"{label}: Quantity", problems, positive=True, max_value=MAX_QTY, max_decimals=3)
        price = _amount(ln.get("unit_price"), f"{label}: Unit Price", problems, positive=False,
                        max_value=MAX_PRICE, max_decimals=4)
        currency = " ".join(str(ln.get("currency") or "").split()).upper()
        if not currency:
            problems.append(f"{label}: Currency is required.")
        elif currencies and currency not in currencies:
            problems.append(f"{label}: Currency {currency} is not in the form's list ({', '.join(sorted(currencies))}).")
        # "Record weight" ticked: the weights that are known are written; a row left blank (or 0, which is not
        # a real weight) is saved with column S empty. Not ticked: no weight is written at all.
        weight = None
        raw_w = ln.get("weight") if record_weight else None
        if raw_w is not None and str(raw_w).strip() != "":
            try:
                is_zero = Decimal(str(raw_w).strip()) == 0
            except Exception:
                is_zero = False  # not a number: _amount below reports it
            if not is_zero:
                weight = _amount(raw_w, f"{label}: Weight", problems, positive=True, max_value=MAX_WEIGHT,
                                 max_decimals=3)
        lines.append({"line_no": i, "product_id": pid, "sku": sku, "part_number": p["part_number"] or "",
                      "repl_no": (p["repl_no"] or "").strip(), "description": (p["description"] or "").strip(),
                      "make": (p["make"] or "").strip(), "location": (p["location"] or "").strip(),
                      "received_date": received, "quantity": qty, "unit_price": price, "currency": currency,
                      "weight": weight})

    if problems:
        raise ImportError_("Please fix: " + " ".join(problems), 422, problems)
    source = " ".join(str(data.get("source") or "").split())[:200] or None
    header = {"party": party, "invoice_no": invoice_no, "invoice_date": invoice_date, "eway_bill": eway, "source": source,
              "record_weight": record_weight}
    return header, lines


# ---------- save, send, read ----------
def create_and_send(conn, sheet: ImportSheet, data: dict[str, Any], opts: dict[str, list[str]]) -> dict[str, Any]:
    """Check and save the invoice, then send it. The same request_id twice = the same entry once."""
    header, lines = validate(conn, data, opts)
    try:
        row = conn.execute(
            """INSERT INTO import_entries (request_id, party, invoice_no, invoice_date, eway_bill, source, record_weight)
               VALUES (%(request_id)s, %(party)s, %(invoice_no)s, %(invoice_date)s, %(eway_bill)s, %(source)s,
                       %(record_weight)s)
               ON CONFLICT (request_id) DO NOTHING RETURNING id""",
            {**header, "request_id": data["request_id"]}).fetchone()
        if row:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO import_lines (entry_id, line_no, product_id, sku, part_number, repl_no, description,
                                                 make, location, received_date, quantity, unit_price, currency, weight)
                       VALUES (%(entry_id)s, %(line_no)s, %(product_id)s, %(sku)s, %(part_number)s, %(repl_no)s,
                               %(description)s, %(make)s, %(location)s, %(received_date)s, %(quantity)s,
                               %(unit_price)s, %(currency)s, %(weight)s)""",
                    [{**ln, "entry_id": row["id"]} for ln in lines])
        else:
            row = conn.execute("SELECT id FROM import_entries WHERE request_id = %s", (data["request_id"],)).fetchone()
            # Same id = double click / retry of the SAME invoice. Different content = a reused form (another tab).
            old = get_entry(conn, row["id"])
            if not _same_entry(old, header, lines):
                conn.rollback()
                raise ImportError_(
                    f"This form was already used for invoice {old['invoice_no']} ({old['party']}), probably in another "
                    "tab or window. Nothing was saved. If this is a different invoice, press SAVE TO IMPORT IN again: "
                    "it will be saved as a new entry.", 409, code="request_reused")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return send(conn, sheet, row["id"], bool(data.get("confirm_duplicate")))


def _same_entry(old: dict[str, Any], header: dict[str, Any], lines: list[dict]) -> bool:
    if any(old[k] != header[k] for k in ("party", "invoice_no", "invoice_date", "eway_bill", "record_weight")):
        return False
    key = lambda ln: (ln["product_id"], ln["received_date"], ln["quantity"], ln["unit_price"], ln["currency"],  # noqa: E731
                      ln["weight"])
    return [key(ln) for ln in old["lines"]] == [key(ln) for ln in lines]


def _sheet_entry(e: dict[str, Any]) -> dict[str, Any]:
    return {
        "party": e["party"], "invoice_no": e["invoice_no"], "invoice_date": e["invoice_date"].isoformat(),
        "eway_bill": e["eway_bill"],
        "items": [{"sku": ln["sku"], "date": ln["received_date"].isoformat(), "quantity": _num(ln["quantity"]),
                   "unit_price": _num(ln["unit_price"]), "currency": ln["currency"],
                   "weight": _num(ln["weight"]) if ln["weight"] is not None else None, "part_no": ln["part_number"],
                   "repl_no": ln["repl_no"], "description": ln["description"], "make": ln["make"],
                   "location": ln["location"]} for ln in e["lines"]],
    }


def _finish(conn, entry_id: int, **fields) -> None:
    sets = ", ".join(f"{k} = %({k})s" for k in fields)
    conn.execute(f"UPDATE import_entries SET {sets}, updated_at = now() WHERE id = %(id)s", {**fields, "id": entry_id})
    conn.commit()


def send(conn, sheet: ImportSheet, entry_id: int, confirm_duplicate: bool = False) -> dict[str, Any]:
    """Send a saved entry (first time, Retry, or 'save anyway' after a duplicate warning), or retry only the
    location tab of an entry already in IMPORT IN. Returns the entry with its new status."""
    claimed = conn.execute(
        """UPDATE import_entries SET status = 'sending', attempts = attempts + 1, updated_at = now()
           WHERE id = %s AND (status IN ('pending', 'failed')
                              OR (status = 'sent' AND location_tab IS NULL)
                              OR (status = 'sending' AND updated_at < now() - interval '3 minutes'))
           RETURNING id""", (entry_id,)).fetchone()
    conn.commit()
    entry = get_entry(conn, entry_id)
    if not claimed:
        if entry["status"] == "sending":
            raise ImportError_("This invoice is being saved right now. Wait a moment, then refresh.", 409)
        if entry["status"] == "cancelled":
            raise ImportError_("This entry was cancelled.", 409)
        return entry  # already saved, location tab done

    was_sent = entry["sent_at"] is not None
    try:
        answer = sheet.save(str(entry["request_id"]), _sheet_entry(entry), confirm_duplicate)
    except ImportSheetError as exc:
        _finish(conn, entry_id, status="sent" if was_sent else "failed",
                **({"location_error": str(exc)} if was_sent else {"error": str(exc), "duplicate_invoice": False}))
        return get_entry(conn, entry_id)
    except Exception as exc:
        _finish(conn, entry_id, status="sent" if was_sent else "failed", error=f"Unexpected error: {exc}")
        raise

    if answer.get("status") == "duplicate_invoice" and was_sent:
        # Only the location tab was being retried, but the script no longer remembers this save
        # (it keeps the last 500): the rows ARE in IMPORT IN, so this stays 'sent'.
        _finish(conn, entry_id, status="sent", location_error=(
            "The location sheet could not be retried from here. Use the form's \"Save new sheet\" button for "
            f"invoice {entry['invoice_no']}."))
    elif answer.get("status") == "duplicate_invoice":
        _finish(conn, entry_id, status="failed", duplicate_invoice=True,
                error=f"Invoice {entry['invoice_no']} of {entry['party']} is already in IMPORT IN "
                      f"({answer.get('rows')} rows, from row {answer.get('first_row')}).")
    elif answer.get("status") == "ok":
        warnings = [str(answer["warning"])] if answer.get("warning") else []
        if answer.get("rows") != len(entry["lines"]):
            warnings.append(f"The sheet reports {answer.get('rows')} rows for {len(entry['lines'])} items. Check IMPORT IN.")
        loc = answer.get("location") or {}
        first_row = answer.get("first_row")
        _finish(conn, entry_id, status="sent", error=None, duplicate_invoice=False,
                sheet_first_row=first_row if isinstance(first_row, int) else entry["sheet_first_row"],
                location_tab=str(loc["tab"]) if loc.get("status") == "ok" and loc.get("tab") else None,
                location_error=None if loc.get("status") == "ok" else str(loc.get("message") or "Location sheet not created."),
                warning=" ".join(warnings) or None, sent_at=entry["sent_at"] or _now(conn))
        remember_weight(conn, entry["party"], entry["record_weight"])  # next time this party starts the same way
    else:
        _finish(conn, entry_id, status="sent" if was_sent else "failed", duplicate_invoice=False,
                error="The Import form script gave an unexpected answer. Retry, or check the script.")
    return get_entry(conn, entry_id)


def _now(conn):
    return conn.execute("SELECT now() AS t").fetchone()["t"]


def cancel(conn, entry_id: int) -> dict[str, Any]:
    """Cancel an entry the sheet refused as a duplicate invoice (so it was certainly never written)."""
    row = conn.execute(
        """UPDATE import_entries SET status = 'cancelled', updated_at = now()
           WHERE id = %s AND status = 'failed' AND duplicate_invoice RETURNING id""", (entry_id,)).fetchone()
    conn.commit()
    if not row:
        get_entry(conn, entry_id)  # 404 if it doesn't exist
        raise ImportError_("Only an entry stopped as a duplicate invoice can be cancelled. Others may already be "
                           "in the sheet: use Retry.", 409)
    return get_entry(conn, entry_id)


def get_entry(conn, entry_id: int) -> dict[str, Any]:
    entry = conn.execute("SELECT * FROM import_entries WHERE id = %s", (entry_id,)).fetchone()
    if not entry:
        raise ImportError_("Import entry not found.", 404)
    entry["lines"] = conn.execute(
        """SELECT line_no, product_id, sku, part_number, repl_no, description, make, location, received_date,
                  quantity, unit_price, currency, weight
           FROM import_lines WHERE entry_id = %s ORDER BY line_no""", (entry_id,)).fetchall()
    totals: dict[str, Decimal] = {}
    for ln in entry["lines"]:
        totals[ln["currency"]] = totals.get(ln["currency"], Decimal(0)) + ln["quantity"] * ln["unit_price"]
    entry["totals"] = {k: str(v.quantize(Decimal("0.01"))) for k, v in totals.items()}
    return entry


def recent(conn, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT e.id, e.status, e.party, e.invoice_no, e.invoice_date, e.eway_bill, e.sheet_first_row,
                  e.location_tab, e.location_error, e.duplicate_invoice, e.error, e.warning, e.created_at, e.sent_at,
                  e.record_weight,
                  count(l.id) AS items, string_agg(DISTINCT l.currency, '/') AS currencies,
                  coalesce(sum(l.quantity * l.unit_price), 0) AS total
           FROM import_entries e LEFT JOIN import_lines l ON l.entry_id = e.id
           WHERE NOT e.is_test
           GROUP BY e.id ORDER BY e.created_at DESC, e.id DESC LIMIT %s""", (limit,)).fetchall()
    return rows
