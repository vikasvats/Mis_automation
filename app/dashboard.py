"""Dashboard: what needs attention in the stock and the orders. Read-only from Google.

Sources (copied into PostgreSQL by the background sync, see stock_sync.run_due):
  * In/Out (Manual)1  - every stock In / Out row of AEE FINAL IMS V3.0
  * IMPORT IN         - imported purchases (In), with the rupee rate in INR-RS
  * Order_Log         - every ordered item ("Order Mgmt System")
  * IMS Closing Stock - product_stock (already synced)

Alerts:
  1. Invoice needed   - In row with a party, column L blank, and column J blank or "NEED INV"
  2. Stock running low - from how fast each item sells (no fixed level yet), with its suppliers
  3. Pending deliveries - ordered (Order_Log) minus sent (Out rows), unless management closed it
  4. Data problems    - rows whose date, quantity, SKU ... the stock formulas may read wrong
"""

from __future__ import annotations

import csv
import io
import logging
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any

import requests

from app.config import get_settings

log = logging.getLogger(__name__)

MANUAL_GID = "1525898616"   # In/Out (Manual)1
IMPORT_GID = "1289813831"   # IMPORT IN
NOT_SUPPLIERS = {"OLDSTOCK", "INTERNALTRANSFER"}  # parties on In rows that are not a purchase
# Names on In rows that are not a supplier (stock corrections, transfers, dismantling, returns ...): checked on the
# real party list (2026-11-27: all 18 matches of the Local Purchase form's dropdown are non-suppliers).
NOT_PURCHASE = re.compile(r"STOCK\s*CORRECTION|OLD\s*STOCK|INTERNAL|STOCK\s*TRANSFER|DISMANTLED|LOOSE\s|REVERSE\s*BOM|"
                          r"OFFICE\s*USE|ITR\s*CONVERT|RETURN|REPLAC|RECOVERED", re.I)


# Kit rows: a kit made (child items Out, "BOM") or taken apart ("REVERSE BOM"), by the platform's Make kit / Take kit
# apart (P.O. NUMBER, column J) or by hand (staff sometimes write it in PARTY NAME, column K). Stock moves only:
# never a sale, a purchase, a supplier or a dispatch to the client, whatever client name is in K.
KIT_ROW = re.compile(r"^\s*(REVERSE\s*)?BOM\b", re.I)


def kit_row(ref: str | None, party: str | None = None) -> bool:
    return bool(KIT_ROW.match(ref or "") or KIT_ROW.match(party or ""))


# A return or a replacement by its P.O. NUMBER (column J): the platform writes RETURN-AEE/ORD/766 (goods back In) and
# REPLACE-AEE/ORD/766 (sent again, free); staff type "RETURN", "Return from ...", "REPLACEMENT", "REPLACMENT" ...
RETURN_OR_REPLACE_REF = re.compile(r"^\s*(RETURN|REPLAC)", re.I)
PLATFORM_REPLACE_REF = re.compile(r"^\s*REPLACE-", re.I)


def not_a_supplier(party: str | None, ref: str | None = None, returns_too: bool = False) -> bool:
    """An In row from this party is not a purchase: no supplier invoice, not a 'last supplier', not 'came in'.
    Also every kit row (ref or party "BOM" / "REVERSE BOM") and every return / replacement (ref RETURN... / REPLAC...:
    a client's goods coming back are not bought from the client). Out rows: not a sale either.
    returns_too=True (the Accounts lists): returns / replacements stay listed (they may still need a Tally entry)."""
    return (party_key(party or "") in NOT_SUPPLIERS or bool(NOT_PURCHASE.search(party or "")) or kit_row(ref, party)
            or (not returns_too and bool(RETURN_OR_REPLACE_REF.match(ref or ""))))


class DashboardError(RuntimeError):
    pass


# --------------------------------------------------------------------------- helpers
def _clean(v: Any) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


@lru_cache(maxsize=100_000)
def norm(v: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(v or "").upper())


_COMPANY_WORDS = re.compile(r"\b(M/S|MS|PVT|PRIVATE|LTD|LIMITED|LLP|CO|COMPANY|THE|AND|&)\b\.?")


@lru_cache(maxsize=100_000)
def party_key(v: Any) -> str:
    """Customer / supplier name without "Pvt Ltd", spaces, dots and plural S, so small spelling differences still
    match: "HARSHA CONSTRUCTION PVT LIMITED" = "Harsha Constructions Pvt. Ltd."."""
    words = re.sub(r"[^A-Z0-9 ]", " ", _COMPANY_WORDS.sub(" ", str(v or "").upper())).split()
    return "".join(w[:-1] if len(w) > 3 and w.endswith("S") and not w.endswith("SS") else w for w in words)


@lru_cache(maxsize=100_000)
def base_sku(sku: str) -> str:
    """AE12184.OFF / .WH / .DEL are the same item kept in another place: Out rows often use the plain AE12184."""
    return str(sku or "").upper().split(".", 1)[0]


def _sends(ln: dict[str, Any]) -> list[dict[str, Any]]:
    """Every dispatch of an order line (the Out rows used for it): [{"date", "qty"}], the oldest first. A part sent
    earlier and the rest today = two entries (one date only showed the last)."""
    s = ln.get("sends") or {}
    return [{"date": d.isoformat() if d else None, "qty": _n(q)}
            for d, q in sorted(s.items(), key=lambda x: (x[0] is None, x[0] or date.min))]


@lru_cache(maxsize=100_000)
def ref_key(v: Any) -> str:
    """A PO / enquiry number usable for matching: it must contain a digit ("BY MAIL", "AEE/ENQ/NA" are not
    numbers and would link different customers), and not be a date the sheet made of it (1970-01-01T...)."""
    s = _clean(v)
    if re.match(r"\d{4}-\d{2}-\d{2}T", s):
        return ""
    k = norm(s)
    return k if re.search(r"\d", k) else ""


@lru_cache(maxsize=200_000)
def similar_party(a: str, b: str) -> bool:
    """Two party keys that are almost the same name (one letter typed differently, or a short form of the
    other like "ORIENTAL" for "ORIENTAL STRUCTURAL ENGINEER")."""
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    if len(short) >= 6 and long_.startswith(short):
        return True
    # a typo keeps the first consonants ("NEETU" / "NITU", "CHAUDHARY" / "CHOUDHARY"); other initials are another
    # company with the same ending ("BGR" / "VPR MINING INFRASTRUCTURE", "BCC" / "KCC BUILDCON", "JPW" / "J INFRATECH")
    return len(short) >= 8 and _initials(a) == _initials(b) and SequenceMatcher(None, a, b).ratio() >= 0.9


def _initials(key: str) -> str:
    """The first three consonants of a party key, a letter typed twice counted once."""
    return re.sub(r"(.)\1+", r"\1", re.sub(r"[AEIOU0-9]", "", key))[:3]


def parse_date(v: Any) -> date | None:
    """dd/mm/yyyy (the sheets' format), also dd-mm-yyyy (typed with dashes, which Sheets keeps as text), or
    yyyy-mm-dd... (Apps Script); anything else -> None. Mixed separators ("29/10-2026") are not a date."""
    s = _clean(v)
    m = re.fullmatch(r"(\d{1,2})([/-])(\d{1,2})\2(\d{4})", s)
    try:
        if m:
            return date(int(m[4]), int(m[3]), int(m[1]))
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None
    return None


def parse_num(v: Any) -> Decimal | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return Decimal(str(v))
    s = _clean(v).replace(",", "").replace("₹", "")
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _text_id(v: Any) -> str:
    """A PO / invoice number: 4300319572.0 from the sheet becomes "4300319572"."""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return _clean(v)


def fy_start(today: date) -> date:
    return date(today.year if today.month >= 4 else today.year - 1, 4, 1)


def _n(v: Decimal | None) -> int | float | None:
    if v is None:
        return None
    v = v if isinstance(v, Decimal) else Decimal(str(v))
    return int(v) if v == v.to_integral_value() else float(v)


# --------------------------------------------------------------------------- reading the tabs
def fetch_tab(gid: str, timeout: float = 180) -> list[list[str]]:
    sid = get_settings().google_sheet_id
    if not sid:
        raise DashboardError("GOOGLE_SHEET_ID is not set.")
    r = requests.get(f"https://docs.google.com/spreadsheets/d/{sid}/export",
                     params={"format": "csv", "gid": gid}, timeout=(10, timeout))
    if r.status_code != 200 or "csv" not in r.headers.get("content-type", ""):
        raise DashboardError(f"Could not read tab {gid} (HTTP {r.status_code}).")
    return list(csv.reader(io.StringIO(r.content.decode("utf-8"))))


def _columns(header: list[str], tab: str, wanted: dict[str, tuple[str, ...]], optional: set[str]) -> dict[str, int | None]:
    head = [_clean(h).upper() for h in header]
    out: dict[str, int | None] = {}
    for key, names in wanted.items():
        out[key] = next((head.index(n) for n in names if n in head), None)
        if out[key] is None and key not in optional:
            raise DashboardError(f'The {tab} tab has no "{names[0]}" column (found: {header[:20]}).')
    return out


MANUAL_COLS = {"sku": ("SKU",), "dir": ("IN/OUT",), "date": ("DATE",), "qty": ("QTY", "QUANTITY"),
               "part": ("PART NO.",), "desc": ("DESCRIPTION",), "make": ("MAKE",), "ref": ("P.O. NUMBER",),
               "party": ("PARTY NAME",), "inv": ("INVOICE NUMBER",), "price": ("UNIT PRICE",), "loc": ("LOCATION",)}
IMPORT_COLS = {"sku": ("SKU",), "dir": ("IN/OUT",), "date": ("DATE",), "qty": ("QUANTITY", "QTY"),
               "part": ("PART NO.",), "desc": ("DESCRIPTION",), "make": ("MAKE",), "ref": ("INVOICE NO.",),
               "party": ("PARTY NAME",), "price": ("INR-RS",), "loc": ("LOCATION",)}


def parse_moves(rows: list[list[str]], source: str) -> list[dict[str, Any]]:
    if not rows:
        raise DashboardError(f"The {source} tab is empty.")
    tab = "In/Out (Manual)1" if source == "manual" else "IMPORT IN"
    c = _columns(rows[0], tab, MANUAL_COLS if source == "manual" else IMPORT_COLS, optional={"inv", "loc", "make", "price", "part", "desc"})

    def get(r: list[str], key: str) -> str:
        i = c.get(key)
        return _clean(r[i]) if i is not None and i < len(r) else ""

    out = []
    for n, r in enumerate(rows[1:], start=2):
        sku = get(r, "sku").upper()
        if not sku:
            continue
        d = get(r, "dir").capitalize()
        out.append({"source": source, "sheet_row": n, "sku": sku, "direction": d if d in ("In", "Out") else "",
                    "move_date": parse_date(get(r, "date")), "date_text": get(r, "date"),
                    "qty": parse_num(get(r, "qty")), "qty_text": get(r, "qty"),
                    "part_number": get(r, "part"), "description": get(r, "desc"), "make": get(r, "make"),
                    "ref": get(r, "ref"), "party": get(r, "party"), "invoice_no": get(r, "inv"),
                    "unit_price": parse_num(get(r, "price")), "location": get(r, "loc")})
    return out


OL_COLS = {"order": ("ORDER NUMBER",), "date": ("ORDER DATE",), "customer": ("CUSTOMER NAME / COMPANY", "CUSTOMER NAME"),
           "po": ("PO NUMBER",), "desc": ("ITEM DESCRIPTION",), "sku": ("SKU CODE",), "part": ("PART NO.",),
           "make": ("MAKE / BRAND",), "qty": ("ORDER RECEIVED QTY",), "price": ("UNIT PRICE",),
           "enq": ("ENQUIRY NUMBER",), "status": ("STATUS",), "quoted": ("QUOTED QTY",)}
# Order_Log column O "Status": an item cancelled from the platform ("CANCELLED by ramesh on 26/11/2026"). The row stays
# (nothing is deleted); the item is then closed everywhere: no picklist, no to-buy, it takes no Out rows and no stock.
CANCELLED = re.compile(r"^\s*CANCEL", re.I)


def is_cancelled(line: dict[str, Any]) -> bool:
    return bool(CANCELLED.match(line.get("status") or ""))


def parse_order_log(header: list[Any], rows: list[list[Any]], first_row: int = 2) -> list[dict[str, Any]]:
    c = _columns([str(h) for h in header], "Order_Log", OL_COLS, optional={"desc", "make", "price", "part", "enq", "status", "quoted"})

    def get(r, key):
        i = c.get(key)
        return r[i] if i is not None and i < len(r) else ""

    out = []
    for n, r in enumerate(rows, start=first_row):
        order, sku = _clean(get(r, "order")), _clean(get(r, "sku")).upper()
        if not order or not sku:
            continue
        out.append({"sheet_row": n, "order_number": order, "order_date": parse_date(get(r, "date")),
                    "customer": _clean(get(r, "customer")), "po_number": _text_id(get(r, "po")), "sku": sku,
                    "part_number": _text_id(get(r, "part")), "description": _clean(get(r, "desc")),
                    "make": _clean(get(r, "make")), "ordered_qty": parse_num(get(r, "qty")),
                    "unit_price": parse_num(get(r, "price")), "enquiry_number": _clean(get(r, "enq")),
                    "status": _clean(get(r, "status")), "quoted_qty": parse_num(get(r, "quoted"))})
    return out


# --------------------------------------------------------------------------- saving the copies
def _guard(conn, name: str, new: int) -> None:
    """A cut-off read from Google must never replace a full copy: far fewer rows than last time = refused."""
    prev = conn.execute("SELECT rows FROM sync_status WHERE name = %s AND last_ok_at IS NOT NULL", (name,)).fetchone()
    conn.commit()
    if prev and prev["rows"] and prev["rows"] >= 100 and new < prev["rows"] * 0.9:
        raise DashboardError(f"only {new:,} rows came back (last time {prev['rows']:,}); it looks incomplete, "
                             "the previous copy is kept")


MOVE_FIELDS = ("source", "sheet_row", "sku", "direction", "move_date", "date_text", "qty", "qty_text", "part_number",
               "description", "make", "ref", "party", "invoice_no", "unit_price", "location")
OL_FIELDS = ("sheet_row", "order_number", "order_date", "customer", "po_number", "sku", "part_number", "description",
             "make", "ordered_qty", "unit_price", "enquiry_number", "status", "quoted_qty")


def _replace(conn, table: str, fields: tuple[str, ...], rows: list[dict[str, Any]], before=None) -> None:
    with conn.transaction():
        if before:      # e.g. note what changed in the sheet since the last copy (same transaction)
            try:
                with conn.transaction():      # a savepoint: if noting the changes fails, the copy is still replaced
                    before(conn)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: changes not noted: %s", table, exc)
        conn.execute(f"DELETE FROM {table}")
        with conn.cursor() as cur, cur.copy(f"COPY {table} ({', '.join(fields)}) FROM STDIN") as copy:
            for r in rows:
                copy.write_row(tuple(r[f] for f in fields))
    conn.commit()


def sync_moves(conn, manual: list[list[str]] | None = None, imported: list[list[str]] | None = None) -> dict[str, Any]:
    from app.stock_sync import _status
    _status(conn, "moves", last_try_at=datetime.now().astimezone())
    try:
        imported = imported if imported is not None else fetch_tab(IMPORT_GID)
        moves = parse_moves(manual if manual is not None else fetch_tab(MANUAL_GID), "manual")
        moves += parse_moves(imported, "import")
        _guard(conn, "moves", len(moves))

        def changes(c) -> None:
            from app import sheet_changes
            old = c.execute(f"SELECT {', '.join(MOVE_FIELDS)} FROM stock_moves").fetchall()
            for src, tab in (("manual", "In/Out (Manual)1"), ("import", "IMPORT IN")):
                sheet_changes.record(c, tab, [r for r in old if r["source"] == src], [r for r in moves if r["source"] == src])
        _replace(conn, "stock_moves", MOVE_FIELDS, moves, changes)
    except Exception as exc:
        conn.rollback()
        _status(conn, "moves", message=f"Not updated: {exc}")
        raise
    _status(conn, "moves", last_ok_at=datetime.now().astimezone(), rows=len(moves), message=f"{len(moves)} rows")
    try:   # Costing: the full IMPORT IN copy (foreign price, currency, factor) from the same rows
        from app import import_history
        import_history.refresh_current(conn, imported)
    except Exception as exc:  # noqa: BLE001  (the stock copy is saved already; this one waits for the next read)
        conn.rollback()
        log.warning("IMPORT IN history copy not refreshed: %s", exc)
    return {"rows": len(moves)}


def sync_order_log(conn, answer: dict[str, Any] | None = None) -> dict[str, Any]:
    """answer: {"header", "rows", "first_row"} as the Order sheet script gives it (all rows)."""
    from app.stock_sync import _status
    _status(conn, "orderlog", last_try_at=datetime.now().astimezone())
    try:
        if answer is None:
            from app.order_sheet import get_order_sheet
            answer = get_order_sheet().order_log()
        lines = parse_order_log(answer["header"], answer["rows"], answer.get("first_row", 2))
        _guard(conn, "orderlog", len(lines))

        def changes(c) -> None:
            from app import sheet_changes
            sheet_changes.record(c, "Order_Log", c.execute(f"SELECT {', '.join(OL_FIELDS)} FROM order_log_lines").fetchall(), lines)
        _replace(conn, "order_log_lines", OL_FIELDS, lines, changes)
    except Exception as exc:
        conn.rollback()
        _status(conn, "orderlog", message=f"Not updated: {exc}")
        raise
    _status(conn, "orderlog", last_ok_at=datetime.now().astimezone(), rows=len(lines), message=f"{len(lines)} items")
    return {"rows": len(lines)}


# --------------------------------------------------------------------------- 1. invoice needed
NEED_INV = re.compile(r"^\s*NEED\s*INV", re.I)


def invoice_needed(conn) -> list[dict[str, Any]]:
    """In rows with a party whose column L is blank and column J blank or "NEED INV(OICE)", one group per delivery."""
    rows = conn.execute("""SELECT sheet_row, sku, move_date, date_text, qty, unit_price, party, ref, part_number, description
                           FROM stock_moves WHERE source = 'manual' AND direction = 'In' AND party <> ''
                           AND invoice_no = '' AND (ref = '' OR ref ~* '^\\s*NEED\\s*INV')
                           ORDER BY move_date DESC NULLS FIRST, sheet_row""").fetchall()
    groups: dict[tuple, dict[str, Any]] = {}
    for r in rows:
        g = groups.setdefault((r["party"], r["move_date"], r["date_text"]), {
            "party": r["party"], "date": r["move_date"].isoformat() if r["move_date"] else None,
            "date_text": r["date_text"], "items": [], "value": Decimal(0), "marked": False})
        g["items"].append({"row": r["sheet_row"], "sku": r["sku"], "part_number": r["part_number"],
                           "description": r["description"], "qty": _n(r["qty"]), "unit_price": _n(r["unit_price"]),
                           "j": r["ref"]})
        g["value"] += (r["qty"] or 0) * (r["unit_price"] or 0)
        g["marked"] = g["marked"] or bool(r["ref"])
    out = [g for g in groups.values() if not not_a_supplier(g["party"], g["items"][0]["j"])]   # STOCK CORRECTION, OLD STOCK ...: no invoice
    for g in out:
        g["value"] = _n(g["value"])
        rows_ = [i["row"] for i in g["items"]]
        g["rows"] = f"{min(rows_)}–{max(rows_)}" if len(rows_) > 1 else str(rows_[0])
    return out


# --------------------------------------------------------------------------- 2. suppliers
def suppliers(conn, skus: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Per SKU: every supplier it was bought from (In rows with a party; not customer returns, not OLD STOCK),
    the most recent first. The first one is the last supplier."""
    keys = sorted({s.upper() for s in skus if s})
    if not keys:
        return {}
    rows = conn.execute("""SELECT sku, party, move_date, qty, unit_price, source, ref, invoice_no, sheet_row
                           FROM stock_moves WHERE direction = 'In' AND party <> '' AND sku = ANY(%s)
                           AND ref !~* '^\\s*RETURN' ORDER BY move_date DESC NULLS LAST, sheet_row DESC""",
                        (keys,)).fetchall()
    out: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for r in rows:
        if not_a_supplier(r["party"], r["ref"]):   # STOCK CORRECTION, ITR CONVERT, kit rows ... are never "the last supplier"
            continue
        s = out[r["sku"]].get(party_key(r["party"]))
        if s is None:
            s = out[r["sku"]][party_key(r["party"])] = {
                "party": r["party"], "times": 0, "qty": Decimal(0), "last_date": r["move_date"].isoformat() if r["move_date"] else None,
                "last_qty": _n(r["qty"]), "last_rate": _n(r["unit_price"]), "min_rate": None,
                "import": r["source"] == "import", "invoice": r["invoice_no"] or r["ref"]}
        s["times"] += 1
        s["qty"] += r["qty"] or 0
        if r["unit_price"]:
            s["min_rate"] = _n(r["unit_price"]) if s["min_rate"] is None else min(s["min_rate"], _n(r["unit_price"]))
    return {k: [{**v, "qty": _n(v["qty"])} for v in d.values()] for k, d in out.items()}


# --------------------------------------------------------------------------- 3. pending deliveries
def _order_lines(conn) -> list[dict[str, Any]]:
    """Every Order_Log item with how much was sent (Out rows) and how much is still pending.

    Out rows are matched first by PO number + SKU (any date), then the rest by customer + SKU, sent on or after
    the order date. Each Out quantity is used once, the oldest order first."""
    lines = conn.execute("""SELECT * FROM order_log_lines WHERE ordered_qty > 0
                            ORDER BY order_date NULLS LAST, sheet_row""").fetchall()
    outs = [o for o in conn.execute("""SELECT sheet_row, sku, move_date, qty, ref, party, invoice_no FROM stock_moves
                                       WHERE source = 'manual' AND direction = 'Out' AND qty > 0
                                       ORDER BY move_date NULLS LAST, sheet_row""").fetchall()
            # a kit's child items going Out ("BOM") are not sent to the client; a replacement from the platform
            # (REPLACE-AEE/ORD/766) is shown on its order, it never counts as delivering an order
            if not kit_row(o["ref"], o["party"]) and not PLATFORM_REPLACE_REF.match(o["ref"] or "")]
    # One invoice = one dispatch: rows of an invoice without a PO number take the PO written on its other rows
    # (only when that invoice carries exactly one PO / enquiry number).
    inv_refs: dict[str, set[str]] = defaultdict(set)
    for o in outs:
        if norm(o["invoice_no"]) and ref_key(o["ref"]):
            inv_refs[norm(o["invoice_no"])].add(ref_key(o["ref"]))
    by_po: dict[tuple, list[dict]] = defaultdict(list)
    by_digits: dict[tuple, list[tuple[str, dict]]] = defaultdict(list)   # PO typed a little differently
    by_cust: dict[tuple, list[dict]] = defaultdict(list)
    for o in outs:
        e = {"date": o["move_date"], "left": o["qty"], "row": o["sheet_row"], "qty": o["qty"]}
        refs = inv_refs.get(norm(o["invoice_no"]), set())
        ref = ref_key(o["ref"]) or (next(iter(refs)) if len(refs) == 1 else "")
        if ref:
            by_po[(ref, base_sku(o["sku"]))].append(e)
            by_digits[(re.sub(r"\D", "", ref), base_sku(o["sku"]))].append((party_key(o["party"]), e))
        by_cust[(party_key(o["party"]), base_sku(o["sku"]))].append(e)

    def take(pool, need, on_or_after=None, sends=None, takes=None, how=""):
        """Use Out quantity from this pool (oldest first). sends: the line's dispatches, {date: qty}, added to.
        takes: the line's Out rows, [(In/Out row, qty used, how it was matched)] (Delete order uses them)."""
        got, last = Decimal(0), None
        for e in pool:
            if need - got <= 0:
                break
            if e["left"] <= 0 or (on_or_after and (e["date"] is None or e["date"] < on_or_after)):
                continue
            q = min(e["left"], need - got)
            e["left"] -= q
            got += q
            if sends is not None:
                sends[e["date"]] = sends.get(e["date"], Decimal(0)) + q
            if takes is not None:
                takes.append((e["row"], q, how))
            if e["date"] and (last is None or e["date"] > last):
                last = e["date"]
        return got, last

    every = [{**ln, "sent": Decimal(0), "last_sent": None, "sends": {}, "takes": [], "cancelled": is_cancelled(ln)}
             for ln in lines]
    res = [ln for ln in every if not ln["cancelled"]]   # a cancelled item takes no Out rows
    for ln in res:  # pass 1: PO number (or enquiry number) + SKU
        for ref in (ln["po_number"], ln.get("enquiry_number")):
            need = ln["ordered_qty"] - ln["sent"]
            # a short PO ("75") could be another customer's PO too: those are matched by customer below instead
            if need > 0 and len(ref_key(ref)) >= 5:
                got, last = take(by_po.get((ref_key(ref), base_sku(ln["sku"])), []), need, sends=ln["sends"],
                                 takes=ln["takes"], how="po")
                ln["sent"] += got
                ln["last_sent"] = max(filter(None, [ln["last_sent"], last]), default=None)
    for ln in res:  # pass 1b: same digits of the PO ("04150-PITHM-26-27" = "04150-PITHM-PO-26-27"), same customer
        need = ln["ordered_qty"] - ln["sent"]
        digits = re.sub(r"\D", "", ref_key(ln["po_number"]))
        if need > 0 and len(digits) >= 4:
            ck = party_key(ln["customer"])
            pool = [e for pk, e in by_digits.get((digits, base_sku(ln["sku"])), []) if similar_party(ck, pk)]
            got, last = take(pool, need, sends=ln["sends"], takes=ln["takes"], how="po")
            ln["sent"] += got
            ln["last_sent"] = max(filter(None, [ln["last_sent"], last]), default=None)
    for ln in res:  # pass 2: customer + SKU, on or after the order date
        need = ln["ordered_qty"] - ln["sent"]
        if need > 0 and ln["order_date"]:
            got, last = take(by_cust.get((party_key(ln["customer"]), base_sku(ln["sku"])), []), need, ln["order_date"],
                             sends=ln["sends"], takes=ln["takes"], how="client")
            ln["sent"] += got
            ln["last_sent"] = max(filter(None, [ln["last_sent"], last]), default=None)
    # pass 3: a near-identical customer name (typed a little differently), same SKU, on or after the order date
    by_sku: dict[str, list[tuple[str, list[dict]]]] = defaultdict(list)
    for (pk, sku), pool in by_cust.items():
        by_sku[sku].append((pk, pool))
    for ln in res:
        need = ln["ordered_qty"] - ln["sent"]
        if need > 0 and ln["order_date"]:
            ck = party_key(ln["customer"])
            for pk, pool in by_sku.get(base_sku(ln["sku"]), []):
                if pk != ck and similar_party(ck, pk):
                    got, last = take(pool, need, ln["order_date"], sends=ln["sends"], takes=ln["takes"], how="client")
                    need -= got
                    ln["sent"] += got
                    ln["last_sent"] = max(filter(None, [ln["last_sent"], last]), default=None)
    # pass 4: punched after dispatching - an Out to this customer up to EARLY_DAYS before the order date that no
    # other order has used
    for ln in res:
        need = ln["ordered_qty"] - ln["sent"]
        if need > 0 and ln["order_date"]:
            ck = party_key(ln["customer"])
            for pk, pool in by_sku.get(base_sku(ln["sku"]), []):
                if need > 0 and similar_party(ck, pk):
                    got, last = take(pool, need, ln["order_date"] - timedelta(days=EARLY_DAYS), sends=ln["sends"],
                                     takes=ln["takes"], how="client")
                    need -= got
                    ln["sent"] += got
                    ln["last_sent"] = max(filter(None, [ln["last_sent"], last]), default=None)
    times = defaultdict(int)
    for ln in res:
        times[(ln["order_number"], ln["sku"])] += 1
    for ln in res:
        ln["repeated"] = times[(ln["order_number"], ln["sku"])] > 1
    sent_to: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))   # for "why is it pending"
    for o in outs:
        if o["move_date"]:
            sent_to[base_sku(o["sku"])][party_key(o["party"])].append(o["move_date"])
    for ln in res:
        ln["pending"] = max(ln["ordered_qty"] - ln["sent"], Decimal(0))
        if ln["pending"] > 0:
            ck = party_key(ln["customer"])
            dates = [x for pk, ds in sent_to.get(base_sku(ln["sku"]), {}).items() if similar_party(ck, pk) for x in ds]
            ln["why"] = ("part" if ln["sent"] > 0 else
                         "used" if any(x >= ln["order_date"] for x in dates) and ln["order_date"] else
                         "older" if dates else "none")
    for ln in every:
        if ln["cancelled"]:
            ln["pending"], ln["repeated"] = ln["ordered_qty"], False
    return every


EARLY_DAYS = 15


def pending_orders(conn, today: date | None = None, all_lines: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    from app.stock_sync import stock_for
    today = today or date.today()
    lines = [ln for ln in (all_lines if all_lines is not None else _order_lines(conn)) if ln["pending"] > 0]
    closed = {(r["order_number"], r["sku"]): r for r in conn.execute(
        "SELECT order_number, sku, note, decided_at FROM order_line_decisions").fetchall()}
    stock = stock_for(conn, [ln["sku"] for ln in lines])
    # The stock goes to the oldest open orders first: 4 in stock and two orders of 4 each -> only the older one
    # is "all in stock", never both.
    left = {k: v for k, v in stock.items() if v is not None}
    free: dict[int, Decimal | None] = {}
    for ln in sorted(lines, key=lambda x: (x["order_date"] or date.max, x["sheet_row"])):
        if (ln["order_number"], ln["sku"]) in closed or ln.get("cancelled") or ln["sku"] not in left:
            continue
        free[ln["sheet_row"]] = max(left[ln["sku"]], Decimal(0))
        left[ln["sku"]] -= min(free[ln["sheet_row"]], ln["pending"])
    orders: dict[str, dict[str, Any]] = {}
    # LIVE stock is not held for OTHER orders, but rows of the SAME order with the same SKU still share it
    # (AE9093 on rows 4058 and 4064: stock 3, 2 + 2 -> the first row 2, the second only 1)
    used_in_order: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for ln in sorted(lines, key=lambda x: x["sheet_row"]):
        o = orders.setdefault(ln["order_number"], {
            "order_number": ln["order_number"], "customer": ln["customer"], "po_number": ln["po_number"],
            "order_date": ln["order_date"].isoformat() if ln["order_date"] else None,
            "age_days": (today - ln["order_date"]).days if ln["order_date"] else None, "lines": []})
        st = stock.get(ln["sku"])
        av = free.get(ln["sheet_row"])           # SHARED: what is left for this order after the older ones
        # LIVE (the user's choice 2026-11-27): the Picklist / Orders Dashboard / Dashboard show the full live stock
        # for every order; nothing is held back for older open orders there. Shortages and the to-buy list still
        # use the shared figure, so the quantity to buy counts all open orders together.
        live = None
        if st is not None and ln["sku"] in left and not ((ln["order_number"], ln["sku"]) in closed or ln.get("cancelled")):
            key = (ln["order_number"], ln["sku"])
            live = max(st - used_in_order[key], Decimal(0))
            used_in_order[key] += min(live, ln["pending"])
        dec = closed.get((ln["order_number"], ln["sku"]))
        if ln.get("cancelled"):
            dec = {"note": f"Cancelled in Order_Log: {ln['status']}"}
        can = lambda f: "closed" if dec else ("all" if f is not None and f >= ln["pending"] else  # noqa: E731
                                              "part" if f is not None and f > 0 else "none")
        o["lines"].append({
            "sheet_row": ln["sheet_row"], "sku": ln["sku"], "part_number": ln["part_number"],
            "description": ln["description"], "make": ln["make"], "ordered": _n(ln["ordered_qty"]),
            "sent": _n(ln["sent"]), "pending": _n(ln["pending"]), "unit_price": _n(ln["unit_price"]),
            "last_sent": ln["last_sent"].isoformat() if ln["last_sent"] else None, "sends": _sends(ln), "stock": _n(st),
            "why": ln.get("why", ""), "repeated": ln.get("repeated", False),
            "closed": bool(dec), "closed_note": dec["note"] if dec else "", "cancelled": bool(ln.get("cancelled")),
            "free": _n(live), "can": can(live),
            "free_shared": _n(av), "can_shared": can(av)})
    out = []
    for o in orders.values():
        open_ = [ln for ln in o["lines"] if not ln["closed"]]
        o["open_lines"] = len(open_)
        o["value"] = _n(sum(Decimal(str(ln["pending"])) * Decimal(str(ln["unit_price"] or 0)) for ln in open_))
        o["can"] = ("closed" if not open_ else "all" if all(ln["can"] == "all" for ln in open_)
                    else "none" if all(ln["can"] == "none" for ln in open_) else "part")
        out.append(o)
    out.sort(key=lambda o: (o["order_date"] or "", o["order_number"]), reverse=True)
    return out


def decide(conn, order_number: str, skus: list[str], close: bool, note: str = "") -> int:
    """Management: the rest of these items will not be delivered (close), or open them again."""
    skus = [s.upper() for s in skus if s]
    if not order_number or not skus:
        raise DashboardError("Choose an order and at least one item.")
    known = {r["sku"] for r in conn.execute(
        "SELECT DISTINCT sku FROM order_log_lines WHERE order_number = %s AND sku = ANY(%s)", (order_number, skus))}
    missing = set(skus) - known
    if missing:
        raise DashboardError(f"{', '.join(sorted(missing))} is not in order {order_number}.")
    with conn.transaction():
        for s in skus:
            if close:
                conn.execute("""INSERT INTO order_line_decisions (order_number, sku, decision, note) VALUES (%s, %s, 'closed', %s)
                                ON CONFLICT (order_number, sku) DO UPDATE SET note = EXCLUDED.note, decided_at = now()""",
                             (order_number, s, note[:300]))
            else:
                conn.execute("DELETE FROM order_line_decisions WHERE order_number = %s AND sku = %s", (order_number, s))
    return len(skus)


# --------------------------------------------------------------------------- picklist (Sales Order page)
def picklist_orders(conn, q: str = "", limit: int = 60, state: str = "",
                    all_lines: list[dict[str, Any]] | None = None, include_cancelled: bool = False) -> list[dict[str, Any]]:
    """Punched orders for the picklist picker, the newest first. q: order number ("684"), PO, enquiry or customer.
    state: "" (all but cancelled), "none" (nothing sent yet), "part" (some left), "done" (everything sent),
    "cancelled" (every item cancelled, nothing sent: hidden everywhere unless asked for)."""
    rows = conn.execute("""SELECT order_number, min(order_date) AS order_date, min(customer) AS customer,
                                  min(po_number) AS po_number, count(*) AS items, max(sheet_row) AS last_row
                           FROM order_log_lines WHERE order_number <> ''
                           GROUP BY order_number ORDER BY max(sheet_row) DESC""").fetchall()
    qn = norm(q)
    if qn:
        digits = qn if qn.isdigit() else None
        def hit(r):
            if digits:  # "684" = AEE/ORD/684 (not 1684)
                return re.search(rf"(^|\D)0*{int(digits)}$", r["order_number"]) is not None or digits in norm(r["po_number"])
            return any(qn in norm(r[k]) for k in ("order_number", "po_number", "customer"))
        rows = [r for r in rows if hit(r)]
        if digits:  # the order with that number before POs that happen to contain the digits
            rows.sort(key=lambda r: re.search(rf"(^|\D)0*{int(digits)}$", r["order_number"]) is None)
    # how far each order got: done (all sent / won't deliver), part (some sent), none (punched, nothing sent yet)
    closed = {(r["order_number"], r["sku"]) for r in conn.execute("SELECT order_number, sku FROM order_line_decisions")}
    stats: dict[str, dict[str, Any]] = defaultdict(lambda: {"items": 0, "left": 0, "sent_any": False, "value_left": Decimal(0),
                                                            "cancelled": 0, "why": ""})
    for ln in (all_lines if all_lines is not None else _order_lines(conn)):
        s = stats[ln["order_number"]]
        s["items"] += 1
        if ln.get("cancelled"):
            s["cancelled"] += 1
            s["why"] = s["why"] or (ln.get("status") or "")
        s["sent_any"] = s["sent_any"] or ln["sent"] > 0
        if ln["pending"] > 0 and (ln["order_number"], ln["sku"]) not in closed and not ln.get("cancelled"):
            s["left"] += 1
            s["value_left"] += ln["pending"] * (ln["unit_price"] or 0)
    out = []
    for r in rows:
        s = stats.get(r["order_number"])
        if s is None:   # only rows without a quantity: nothing to send
            s = {"items": r["items"], "left": 0, "sent_any": False, "value_left": Decimal(0)}
        st = "done" if not s["left"] else "part" if s["sent_any"] else "none"
        if s.get("cancelled") and s["cancelled"] == s["items"] and not s["sent_any"]:
            st = "cancelled"
        if (state and st != state) or (st == "cancelled" and not include_cancelled and state != "cancelled"):
            continue
        why = s.get("why") or ""
        out.append({"order_number": r["order_number"], "order_date": r["order_date"].isoformat() if r["order_date"] else None,
                    "customer": r["customer"], "po_number": r["po_number"], "items": s["items"], "left": s["left"],
                    "value_left": _n(s["value_left"]), "state": st,
                    "cancel_reason": why.split(" · ", 1)[1] if st == "cancelled" and " · " in why else ""})
        if len(out) >= limit:
            break
    return out


def picklist(conn, order_number: str) -> dict[str, Any]:
    """Every item of one punched order as the PICKLIST sheet shows it - location, live stock - plus what was already
    sent (Out rows), what is still to send and the live stock for this order (nothing held for older orders; rows of
    this order with the same SKU share it)."""
    from app.stock_sync import stock_for
    num = order_number.strip().upper()
    all_lines = _order_lines(conn)
    mine = [ln for ln in all_lines if ln["order_number"].upper() == num]
    if not mine:
        raise DashboardError(f"Order {order_number} is not in Order_Log (yet).")
    pend = {ln["sheet_row"]: ln for o in pending_orders(conn, all_lines=all_lines) if o["order_number"].upper() == num
            for ln in o["lines"]}
    skus = [ln["sku"] for ln in mine]
    prod = {r["sku"]: r for r in conn.execute(
        "SELECT upper(sku) AS sku, part_number, description, extra FROM products WHERE is_active AND upper(sku) = ANY(%s)",
        ([s.upper() for s in skus],)).fetchall()}
    stock = stock_for(conn, skus)
    from app.local_purchase import open_for_order
    from app.picklist_save import for_order
    buying = open_for_order(conn, mine[0]["order_number"])
    first = mine[0]
    out_lines = []
    for ln in sorted(mine, key=lambda x: x["sheet_row"]):
        p = prod.get(ln["sku"].upper())
        ex = (p or {}).get("extra") or {}
        pl = pend.get(ln["sheet_row"])
        to_send = ln["pending"]
        free = Decimal(str(pl["free"])) if pl and pl["free"] is not None else None
        status = ("sent" if to_send <= 0 else pl["can"] if pl else "none")
        pick = min(to_send, free) if status in ("all", "part") and free is not None else Decimal(0)
        out_lines.append({
            "sheet_row": ln["sheet_row"], "sku": ln["sku"], "known": p is not None,
            "part_number": ln["part_number"] or (p or {}).get("part_number") or "",
            "repl_no": ex.get("REPL. NO.", ""), "description": ln["description"] or (p or {}).get("description") or "",
            "make": ln["make"] or ex.get("MAKE", ""), "location": ex.get("LOCATION", ""),
            "unit_price": _n(ln["unit_price"]), "ordered": _n(ln["ordered_qty"]), "sent": _n(ln["sent"]),
            "to_send": _n(to_send), "stock": _n(stock.get(ln["sku"].upper())), "free": _n(free),
            "pick": _n(pick), "status": status,
            # short = what has to be bought for this order (to send - free now); buying = on the Local Purchase list
            "short": _n(max(to_send - (free or 0), Decimal(0))) if status in ("part", "none") else 0,
            "buying": _n(buying.get(ln["sku"].upper())),
            "closed_note": pl["closed_note"] if pl else "", "cancelled": bool(ln.get("cancelled")),
            "repeated": ln.get("repeated", False),
            "last_sent": ln["last_sent"].isoformat() if ln["last_sent"] else None, "sends": _sends(ln)})
    count = lambda s: sum(1 for x in out_lines if x["status"] == s)  # noqa: E731
    return {"order_number": first["order_number"], "customer": first["customer"], "po_number": first["po_number"],
            "enquiry_number": first.get("enquiry_number", ""),
            "order_date": first["order_date"].isoformat() if first["order_date"] else None,
            "lines": out_lines, "counts": {s: count(s) for s in ("all", "part", "none", "sent", "closed")},
            "saved": for_order(conn, first["order_number"])}


# --------------------------------------------------------------------------- Shortages (Purchase & IMS page)
def shortages(conn) -> dict[str, Any]:
    """Every punched order with items the stock can't cover, the newest order first. Same figures as the Picklist:
    free stock goes to the oldest open orders first; short = still to send - free stock for this order. Items marked
    "won't deliver" are left out. kind: out (no free stock) / low (some, not enough) / buy (already on the to-buy
    list for the whole short quantity). Read-only."""
    all_lines = _order_lines(conn)
    items_in_order: dict[str, int] = defaultdict(int)
    for ln in all_lines:
        items_in_order[ln["order_number"]] += 1
    buying: dict[tuple[str, str], Decimal] = {
        (r["order_number"].upper(), r["sku"].upper()): r["qty"] for r in conn.execute(
            """SELECT order_number, sku, sum(qty) AS qty FROM purchase_requests WHERE status = 'open'
               GROUP BY order_number, sku""").fetchall()}
    pend = pending_orders(conn, all_lines=all_lines)
    all_skus = sorted({ln["sku"].upper() for o in pend for ln in o["lines"]})
    prod = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra FROM products
           WHERE upper(sku) = ANY(%s) ORDER BY upper(sku), is_active DESC, id DESC""", (all_skus,)).fetchall()} if all_skus else {}
    orders: list[dict[str, Any]] = []
    for o in pend:
        by_sku: dict[str, dict[str, Any]] = {}
        for ln in o["lines"]:
            if ln["closed"]:
                continue
            pending = Decimal(str(ln["pending"]))
            # SHARED stock (older orders first): the quantity to buy counts every open order together
            free = Decimal(str(ln["free_shared"])) if ln["free_shared"] is not None else None
            short = pending - max(free or Decimal(0), Decimal(0))
            if short <= 0:
                continue
            known = ln["sku"].upper() in prod
            # The same real SKU on two rows of an order = one item, as on the to-buy list. A SKU that is not in the
            # ITEM LIST ("X" typed for several different items) is NOT merged: each row stays its own line.
            key = ln["sku"].upper() if known else f"{ln['sku'].upper()}#{ln['sheet_row']}"
            value = short * Decimal(str(ln["unit_price"] or 0))          # each row at its own price
            x = by_sku.get(key)
            if x:
                x["to_send"] += pending
                x["short"] += short
                x["value"] += value
                x["prices_differ"] = x["prices_differ"] or ln["unit_price"] != x["unit_price"]
                continue
            by_sku[key] = {"sku": ln["sku"], "row_key": key, "known": known, "part_number": ln["part_number"],
                           "description": ln["description"], "make": ln["make"], "unit_price": ln["unit_price"],
                           "prices_differ": False, "to_send": pending, "free": free, "stock": ln["stock"],
                           "short": short, "value": value}
        if not by_sku:
            continue
        lines = list(by_sku.values())
        for x in lines:
            x["buying"] = buying.get((o["order_number"].upper(), x["sku"].upper()), Decimal(0)) if x["known"] else Decimal(0)
        orders.append({"order_number": o["order_number"], "order_date": o["order_date"], "customer": o["customer"],
                       "po_number": o["po_number"], "items": items_in_order.get(o["order_number"], len(o["lines"])),
                       "lines": lines})
    skus = sorted({x["sku"].upper() for o in orders for x in o["lines"] if x["known"]})
    sup = suppliers(conn, skus)
    conn.commit()
    counts = {"orders": len(orders), "out": 0, "low": 0, "buy": 0, "value": Decimal(0)}
    for o in orders:
        value = Decimal(0)
        for x in o["lines"]:
            p = prod.get(x["sku"].upper())
            ex = (p or {}).get("extra") or {}
            x["part_number"] = x["part_number"] or (p or {}).get("part_number") or ""
            x["description"] = x["description"] or (p or {}).get("description") or ""
            x["make"] = x["make"] or ex.get("MAKE", "")
            x["location"] = ex.get("LOCATION", "")
            x["kind"] = "buy" if x["known"] and x["buying"] >= x["short"] else "out" if (x["free"] or 0) <= 0 else "low"
            counts[x["kind"]] += 1
            value += x["value"]
            last = (sup.get(x["sku"].upper()) or [None])[0] if x["known"] else None
            x["supplier"] = last and {k: last[k] for k in ("party", "last_date", "last_rate", "last_qty", "import")}
            for k in ("to_send", "free", "short", "buying", "value"):
                x[k] = _n(x[k])
        o["value"] = _n(value)
        o["worst"] = "out" if any(x["kind"] == "out" for x in o["lines"]) else \
                     "low" if any(x["kind"] == "low" for x in o["lines"]) else "buy"
        counts["value"] += value
    counts["value"] = _n(counts["value"])
    orders.sort(key=lambda o: (o["order_date"] or "", o["order_number"]), reverse=True)   # the newest first
    return {"orders": orders, "counts": counts}


# --------------------------------------------------------------------------- Orders Dashboard (cards)
def orders_board(conn) -> dict[str, Any]:
    """One card per punched order, the newest first: state (none / part / done), how many items were sent, and every
    item still to send with ordered, sent, live stock for this order and what is still short. Same figures as the
    Picklist (the whole live stock, nothing held for older orders); Shortages instead gives the stock to the oldest
    orders first, to buy for all open orders together. kind: ready / low / out. Read-only."""
    all_lines = _order_lines(conn)
    orders = picklist_orders(conn, limit=1_000_000, all_lines=all_lines, include_cancelled=True)
    pend = {o["order_number"]: o for o in pending_orders(conn, all_lines=all_lines)}
    buying: dict[tuple[str, str], Decimal] = {
        (r["order_number"].upper(), r["sku"].upper()): r["qty"] for r in conn.execute(
            """SELECT order_number, sku, sum(qty) AS qty FROM purchase_requests WHERE status = 'open'
               GROUP BY order_number, sku""").fetchall()}
    skus = sorted({ln["sku"].upper() for o in pend.values() for ln in o["lines"]})
    loc = {r["sku"]: r["loc"] or "" for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, extra->>'LOCATION' AS loc FROM products
           WHERE upper(sku) = ANY(%s) ORDER BY upper(sku), is_active DESC, id DESC""", (skus,)).fetchall()} if skus else {}
    conn.commit()
    out = []
    for o in orders:
        lines = []
        for ln in (pend.get(o["order_number"]) or {}).get("lines", []):
            if ln["closed"]:
                continue
            pending = Decimal(str(ln["pending"]))
            free = Decimal(str(ln["free"])) if ln["free"] is not None else None
            short = max(pending - max(free or Decimal(0), Decimal(0)), Decimal(0))
            lines.append({"sheet_row": ln["sheet_row"], "sku": ln["sku"], "part_number": ln["part_number"],
                          "description": ln["description"],
                          "known": ln["sku"].upper() in loc,     # in the ITEM LIST ("X" placeholders are not: never bought)
                          "location": loc.get(ln["sku"].upper(), ""), "ordered": ln["ordered"], "sent": ln["sent"],
                          "to_send": ln["pending"], "stock": ln["stock"], "free": ln["free"], "short": _n(short),
                          "kind": "ready" if short <= 0 else "out" if (free or 0) <= 0 else "low",
                          "buying": _n(buying.get((o["order_number"].upper(), ln["sku"].upper()), Decimal(0)))})
        mine = (pend.get(o["order_number"]) or {}).get("lines", [])
        cancelled = sum(1 for ln in mine if ln.get("cancelled"))
        closed = sum(1 for ln in mine if ln["closed"]) - cancelled
        # sent = really sent; items marked "won't deliver" and cancelled items are counted apart (they are not "sent")
        out.append({**o, "sent_items": o["items"] - o["left"] - closed - cancelled, "closed_items": closed,
                    "cancelled_items": cancelled, "lines": lines})
    return {"orders": out}


# ---------------------------------------------------------------- results kept until the data changes
_cache: dict[str, tuple[Any, Any]] = {}
_cache_lock = __import__("threading").Lock()


def data_version(conn) -> tuple:
    """Changes whenever what the Orders Dashboard / Shortages show can change: a sheet read (stock, In/Out,
    Order_Log, item list), the to-buy list, a "won't deliver" decision, an edit from the platform."""
    r = conn.execute("""SELECT (SELECT array_agg(name || last_ok_at::text ORDER BY name) FROM sync_status) AS synced,
                               (SELECT max(updated_at)::text || count(*) FROM purchase_requests) AS buying,
                               (SELECT max(decided_at)::text || count(*) FROM order_line_decisions) AS decisions,
                               (SELECT max(id) FROM sheet_edits WHERE status = 'written') AS edits""").fetchone()
    conn.commit()
    return (tuple(r["synced"] or ()), r["buying"], r["decisions"], r["edits"])


def cached(conn, name: str, fn) -> Any:
    """fn(conn), computed again only when data_version changed (100 staff reloading every 2 minutes = one
    computation per sheet read, not one per reload)."""
    v = data_version(conn)
    with _cache_lock:
        hit = _cache.get(name)
    if hit and hit[0] == v:
        return hit[1]
    result = fn(conn)
    with _cache_lock:
        _cache[name] = (v, result)
    return result


# --------------------------------------------------------------------------- 2. stock running low
def running_low(conn, days: int = 90, cover_days: int = 30, min_times: int = 2,
                pending: list[dict[str, Any]] | None = None, today: date | None = None) -> list[dict[str, Any]]:
    """Items that will run out soon, judged by how fast they sold in the last `days` days:
    days left = closing stock / (sold ÷ days). Listed when out of stock, under `cover_days` days left,
    or when open orders need more than the stock."""
    today = today or date.today()
    # a period reaching back before the first Out row (the year's sheet starts in April) would make every item
    # look slower than it is: count only the days that have data
    first = conn.execute("""SELECT min(move_date) AS d FROM stock_moves WHERE source = 'manual' AND direction = 'Out'
                            AND move_date >= %s""", (fy_start(today),)).fetchone()["d"]   # this sheet = this year
    if first and (today - first).days + 1 < days:
        days = max((today - first).days + 1, 1)
    sold = {r["sku"]: r for r in conn.execute(
        """SELECT sku, sum(qty) AS qty, count(*) AS times, count(DISTINCT party) AS customers, max(move_date) AS last
           FROM stock_moves WHERE source = 'manual' AND direction = 'Out' AND qty > 0
           AND move_date > %s AND move_date <= %s GROUP BY sku""", (today - timedelta(days=days), today)).fetchall()}
    demand: dict[str, Decimal] = defaultdict(Decimal)
    for o in pending if pending is not None else pending_orders(conn, today):
        for ln in o["lines"]:
            if not ln["closed"]:
                demand[ln["sku"]] += Decimal(str(ln["pending"]))
    keys = sorted(set(sold) | set(demand))
    stock = {r["sku"]: r["closing_stock"] for r in conn.execute(
        "SELECT sku, closing_stock FROM product_stock WHERE sku = ANY(%s)", (keys,))}
    info = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra->>'MAKE' AS make
           FROM products WHERE upper(sku) = ANY(%s) ORDER BY upper(sku), is_active DESC, id DESC""", (keys,))}
    out = []
    for sku in keys:
        if sku not in info:  # an Order_Log SKU typed wrong ("2K6830 - RING"): listed under "Data to check"
            continue
        s = sold.get(sku)
        st = stock.get(sku) or Decimal(0)
        need = demand.get(sku, Decimal(0))
        per_day = (s["qty"] / days) if s else Decimal(0)
        left = (st / per_day) if per_day > 0 else None
        reasons = []
        if need > st:
            reasons.append("orders")
        if s and s["times"] >= min_times:
            if st <= 0:
                reasons.append("out")
            elif left is not None and left < cover_days:
                reasons.append("low")
        if not reasons:
            continue
        p = info.get(sku) or {}
        out.append({"sku": sku, "part_number": p.get("part_number") or "", "description": p.get("description") or "",
                    "make": p.get("make") or "", "stock": _n(st), "sold": _n(s["qty"]) if s else 0,
                    "times": s["times"] if s else 0, "customers": s["customers"] if s else 0,
                    "last_sold": s["last"].isoformat() if s and s["last"] else None,
                    "per_month": round(float(per_day) * 30, 1), "days_left": None if left is None else int(left),
                    "pending": _n(need), "short": _n(max(need - st, Decimal(0))), "reasons": reasons})
    sup = suppliers(conn, [r["sku"] for r in out])
    try:   # marked "Ordered" on the Reorder page, not yet in
        from app.reorder import on_order_by_sku
        ordered = on_order_by_sku(conn, today)
    except Exception as exc:  # noqa: BLE001  (the Dashboard must still show without it)
        conn.rollback()
        log.warning("on order not shown: %s", exc)
        ordered = {}
    for r in out:
        r["suppliers"] = sup.get(r["sku"], [])
        r["on_order"] = ordered.get(r["sku"])
    rank = {"orders": 0, "out": 1, "low": 2}
    out.sort(key=lambda r: (min(rank[x] for x in r["reasons"]), r["days_left"] if r["days_left"] is not None else -1,
                            -r["times"]))
    return out


# --------------------------------------------------------------------------- 4. data problems
def data_problems(conn, today: date | None = None, limit: int = 400,
                  all_lines: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    today = today or date.today()
    start = fy_start(today)
    end = date(start.year + 1, 3, 31)
    moves = conn.execute("""SELECT source, sheet_row, sku, direction, move_date, date_text, qty, qty_text, party, ref,
                                   invoice_no FROM stock_moves ORDER BY source, sheet_row""").fetchall()
    known = {r["s"] for r in conn.execute("SELECT DISTINCT upper(sku) AS s FROM products WHERE sku IS NOT NULL")}
    found: list[dict[str, Any]] = []

    def add(m, kind, detail):
        found.append({"tab": "In/Out (Manual)1" if m["source"] == "manual" else "IMPORT IN", "row": m["sheet_row"],
                      "sku": m["sku"], "kind": kind, "detail": detail})

    seen: dict[tuple, int] = {}
    for m in moves:
        opening = m["source"] == "manual" and m["move_date"] == start and not m["party"]
        if not m["direction"]:
            add(m, "In/Out blank", "neither In nor Out")
        if not m["date_text"]:
            add(m, "Date blank", "")
        elif m["move_date"] is None:
            add(m, "Date not valid", f'"{m["date_text"]}" (use dd/mm/yyyy)')
        elif not start <= m["move_date"] <= end:
            add(m, "Date outside this year", m["date_text"])
        elif m["move_date"] > today + timedelta(days=1):
            add(m, "Date in the future", m["date_text"])
        if m["qty"] is None:
            if m["qty_text"] or not opening:
                add(m, "Quantity not a number" if m["qty_text"] else "Quantity blank", m["qty_text"])
        elif m["qty"] < 0 or (m["qty"] == 0 and not opening):
            add(m, "Quantity 0 or less", m["qty_text"])
        if m["direction"] and not m["party"] and not m["ref"] and not opening:  # J often says why (INTERNAL STOCK)
            add(m, "Party name blank", m["direction"])
        if m["sku"] not in known:
            add(m, "SKU not in ITEM LIST", m["sku"])
        if not opening and m["direction"]:
            k = (m["source"], m["sku"], m["direction"], m["move_date"], m["qty"], party_key(m["party"]),
                 norm(m["ref"]), norm(m["invoice_no"]))
            if k in seen:
                add(m, "Possible double entry", f"same as row {seen[k]}")
            else:
                seen[k] = m["sheet_row"]
    for r in conn.execute("""SELECT sheet_row, order_number, sku FROM order_log_lines WHERE sku <> ''
                             AND sku NOT IN (SELECT upper(sku) FROM products WHERE sku IS NOT NULL) ORDER BY sheet_row"""):
        found.append({"tab": "Order_Log", "row": r["sheet_row"], "sku": r["sku"], "kind": "Order_Log SKU not in ITEM LIST",
                      "detail": f"{r['order_number']}: this item can't be matched with stock or Out rows"})
    # The same SKU on several rows of one order is normal (one row per machine on the PO; usually all were sent).
    # Only flagged when exactly ONE row's quantity went out: that looks like a row punched twice.
    groups: dict[tuple, list] = defaultdict(list)
    for ln in all_lines if all_lines is not None else _order_lines(conn):
        if not ln.get("cancelled"):
            groups[(ln["order_number"], ln["sku"])].append(ln)
    for (order, sku), ls in groups.items():
        if len(ls) < 2:
            continue
        sent, total = sum(x["sent"] for x in ls), sum(x["ordered_qty"] for x in ls)
        if 0 < sent < total and any(sent == x["ordered_qty"] for x in ls):
            qtys = " + ".join(str(_n(x["ordered_qty"])) for x in ls)
            found.append({"tab": "Order_Log", "row": min(x["sheet_row"] for x in ls), "sku": sku,
                          "kind": "Possible double punch",
                          "detail": f"{order}: {len(ls)} rows ({qtys}) but only {_n(sent)} went out. Punched twice? "
                                    "If yes, close the extra with \"Don't deliver\"."})
    for r in conn.execute("""SELECT min(sheet_row) AS row, order_number, count(*) AS n,
                                    bool_or(customer = '') AS no_cust, bool_or(ordered_qty IS NULL OR ordered_qty <= 0) AS no_qty
                             FROM order_log_lines GROUP BY order_number
                             HAVING bool_or(customer = '') OR bool_or(ordered_qty IS NULL OR ordered_qty <= 0) ORDER BY 1"""):
        what = " and ".join(x for x, on in (("customer name blank", r["no_cust"]),
                                            ("an item with no Order Received QTY", r["no_qty"])) if on)
        found.append({"tab": "Order_Log", "row": r["row"], "sku": "", "kind": "Order_Log row incomplete",
                      "detail": f"{r['order_number']}: {what}; its delivery can't be tracked properly"})
    for r in conn.execute("""SELECT min(sheet_row) AS row, order_number, min(po_number) AS po FROM order_log_lines
                             WHERE po_number ~ '^\\d{4}-\\d{2}-\\d{2}T' GROUP BY order_number ORDER BY 1"""):
        found.append({"tab": "Order_Log", "row": r["row"], "sku": "", "kind": "PO number became a date",
                      "detail": f"{r['order_number']}: PO shows as {r['po'][:10]}; type the real PO number as plain text"})
    for r in conn.execute("SELECT sku, closing_stock FROM product_stock WHERE closing_stock < 0 ORDER BY sku"):
        found.insert(0, {"tab": "IMS", "row": None, "sku": r["sku"], "kind": "Closing stock below 0",
                         "detail": f"{_n(r['closing_stock'])}: more went Out than came In"})
    counts: dict[str, int] = defaultdict(int)
    for f in found:
        counts[f["kind"]] += 1
    return {"total": len(found), "counts": dict(counts), "rows": found[:limit]}


# --------------------------------------------------------------------------- everything for the page
def overview(conn, days: int = 90, cover_days: int = 30, min_times: int = 2, today: date | None = None) -> dict[str, Any]:
    from app.stock_sync import status
    today = today or date.today()
    lines = _order_lines(conn)          # the slow part: done once for the whole page
    pend = pending_orders(conn, today, all_lines=lines)
    low = running_low(conn, days, cover_days, min_times, pending=pend, today=today)
    inv = invoice_needed(conn)
    prob = data_problems(conn, today, all_lines=lines)
    from app.picklist_save import over_stock_alerts
    picks = over_stock_alerts(conn)     # picklists saved with more than the stock
    open_orders = [o for o in pend if o["open_lines"]]
    return {
        "summary": {
            "invoice_groups": len(inv), "invoice_rows": sum(len(g["items"]) for g in inv),
            "low": sum(1 for r in low if "low" in r["reasons"]), "out": sum(1 for r in low if "out" in r["reasons"]),
            "short_for_orders": sum(1 for r in low if "orders" in r["reasons"]),
            "pending_orders": len(open_orders), "pending_lines": sum(o["open_lines"] for o in open_orders),
            "deliver_now": sum(1 for o in open_orders for ln in o["lines"] if ln["can"] == "all"),
            "problems": prob["total"],
            "pick_short": sum(1 for a in picks if a["short_now"]),
        },
        "settings": {"days": days, "cover_days": cover_days, "min_times": min_times},
        "invoice_needed": inv, "running_low": low, "pending": pend, "problems": prob, "pick_alerts": picks,
        "synced": status(conn), "today": today.isoformat(),
    }
