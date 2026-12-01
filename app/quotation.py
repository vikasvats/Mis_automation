"""Quotations (step 1, 2026-12-01): saved in the platform only, and the rate suggestions for their lines.

For every SKU of the quotation, from what the platform already has:
  * last sold to THIS party: Order_Log (the rate the client actually ordered at), with the order no. and date;
  * last sold to anyone: Order_Log, the newest order of that SKU (another client);
  * last purchase cost: the newest In row with a supplier in In/Out (Manual)1 (local purchase) or IMPORT IN (₹ landed),
    so the page can show the margin;
  * stock now and location.
Saving, numbering and approval come later (the user's decisions)."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from app.dashboard import _n, base_sku, not_a_supplier, party_key

GST_DEFAULT = Decimal(18)
HSN_DEFAULT = "84314990"


def _d(v) -> str | None:
    return v.isoformat() if v else None


def suggest(conn, party: str, skus: list[str]) -> dict[str, Any]:
    from app.stock_sync import stock_for
    keys = sorted({str(s or "").strip().upper() for s in skus if str(s or "").strip()})[:300]
    if not keys:
        return {"items": {}}
    bases = sorted({base_sku(k) for k in keys})
    pk = party_key(party or "")
    sold = conn.execute("""SELECT order_number, order_date, customer, upper(sku) AS sku, ordered_qty, unit_price, status
                           FROM order_log_lines WHERE unit_price > 0 AND split_part(upper(sku), '.', 1) = ANY(%s)
                           ORDER BY order_date DESC NULLS LAST, sheet_row DESC""", (bases,)).fetchall()
    cost = conn.execute("""SELECT source, upper(sku) AS sku, move_date, party, ref, unit_price, qty FROM stock_moves
                           WHERE direction = 'In' AND unit_price > 0 AND party <> '' AND ref !~* '^\\s*RETURN'
                             AND split_part(upper(sku), '.', 1) = ANY(%s)
                           ORDER BY move_date DESC NULLS LAST, sheet_row DESC""", (bases,)).fetchall()
    prods = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra->>'MAKE' AS make,
                  extra->>'LOCATION' AS location FROM products WHERE upper(sku) = ANY(%s) ORDER BY upper(sku), is_active DESC, id DESC""",
        (keys,)).fetchall()}
    stock = stock_for(conn, keys)
    conn.commit()
    out: dict[str, Any] = {}
    for k in keys:
        b = base_sku(k)
        mine = [r for r in sold if base_sku(r["sku"]) == b and not re.match(r"\s*CANCEL", r["status"] or "", re.I)]
        to_party = next((r for r in mine if pk and party_key(r["customer"]) == pk), None)
        anyone = next((r for r in mine if not pk or party_key(r["customer"]) != pk), None)
        buy = next((r for r in cost if base_sku(r["sku"]) == b and not not_a_supplier(r["party"], r["ref"])), None)
        p = prods.get(k, {})
        out[k] = {
            "part_number": p.get("part_number"), "description": p.get("description"), "make": p.get("make"),
            "location": p.get("location"), "stock": _n(stock.get(k)), "hsn": HSN_DEFAULT,
            "last_sold_party": {"rate": _n(to_party["unit_price"]), "date": _d(to_party["order_date"]),
                                "order": to_party["order_number"], "qty": _n(to_party["ordered_qty"])} if to_party else None,
            "last_sold_any": {"rate": _n(anyone["unit_price"]), "date": _d(anyone["order_date"]), "customer": anyone["customer"],
                              "order": anyone["order_number"]} if anyone else None,
            "times_sold": len(mine),
            "last_cost": {"rate": _n(buy["unit_price"]), "date": _d(buy["move_date"]), "supplier": buy["party"],
                          "source": "IMPORT IN" if buy["source"] == "import" else "local purchase"} if buy else None,
        }
    return {"items": out}


# ================================================================ saving (step 1)
import uuid  # noqa: E402
from datetime import date, timedelta  # noqa: E402
from decimal import InvalidOperation  # noqa: E402

MAX_LINES = 300
MAX_QTY = Decimal(1_000_000)
MAX_RATE = Decimal(100_000_000)
VALID_DAYS = 10


class QuoteError(ValueError):
    def __init__(self, message: str, status_code: int = 422, code: str = ""):
        super().__init__(message)
        self.status_code, self.code = status_code, code


def fy_of(d: date) -> str:
    """The financial year (April - March) of a date: 01/12/2026 -> "26-27"."""
    y = d.year % 100 if d.month >= 4 else (d.year - 1) % 100
    return f"{y:02d}-{(y + 1) % 100:02d}"


def quote_no(fy: str, seq: int) -> str:
    return f"AEE/Q/{fy}/{seq:03d}"


def next_number(conn, on: date | None = None) -> str:
    """The number the NEXT save would get now (a preview only: whoever saves first takes it)."""
    fy = fy_of(on or date.today())
    r = conn.execute("SELECT last FROM quote_counters WHERE fy = %s", (fy,)).fetchone()
    conn.commit()
    return quote_no(fy, (r["last"] if r else 0) + 1)


def _txt(v: Any, n: int) -> str:
    return " ".join(str(v if v is not None else "").split())[:n]


def _dec(v: Any, what: str, lo: Decimal, hi: Decimal, blank_ok: bool = False) -> Decimal | None:
    s = str(v if v is not None else "").replace(",", "").replace("₹", "").strip()
    if not s:
        if blank_ok:
            return None
        raise QuoteError(f"{what} is missing.")
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise QuoteError(f"{what} is not a number.") from None
    if not d.is_finite() or d < lo or d > hi:
        raise QuoteError(f"{what} must be from {_n(lo)} to {_n(hi)}.")
    return d


def _date(v: Any, what: str) -> date:
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise QuoteError(f"{what} is not a date.") from None


def _check(conn, data: dict[str, Any]) -> tuple[dict, list[dict]]:
    party = _txt(data.get("party"), 200)
    if not party:
        raise QuoteError("Choose the client.")
    qd = _date(data.get("quote_date") or date.today().isoformat(), "Quotation date")
    if qd > date.today() + timedelta(days=1) or qd < date.today() - timedelta(days=400):
        raise QuoteError("The quotation date must be about today.")
    valid = _date(data["valid_until"], "Valid until") if data.get("valid_until") else qd + timedelta(days=VALID_DAYS)
    if valid < qd:
        raise QuoteError("Valid until can't be before the quotation date.")
    raw = data.get("lines") or []
    if not raw:
        raise QuoteError("Add at least one item.")
    if len(raw) > MAX_LINES:
        raise QuoteError(f"Too many items (at most {MAX_LINES}).")
    skus = [str(x.get("sku") or "").strip().upper() for x in raw]
    prods = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra->>'MAKE' AS make
           FROM products WHERE is_active AND upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC""", (skus,)).fetchall()}
    conn.commit()
    info = suggest(conn, party, skus)["items"]
    lines = []
    for i, (x, sku) in enumerate(zip(raw, skus), start=1):
        p = prods.get(sku)
        if p is None:
            raise QuoteError(f"Line {i}: {sku or 'no SKU'} is not in the item list.")
        qty = _dec(x.get("qty"), f"Line {i} ({sku}): qty", Decimal("0.001"), MAX_QTY)
        rate = _dec(x.get("rate"), f"Line {i} ({sku}): rate", Decimal(0), MAX_RATE, blank_ok=True)
        inf = info.get(sku, {})
        lines.append({"line_no": i, "sku": sku, "part_number": p["part_number"] or "", "description": p["description"] or "",
                      "make": p["make"] or "", "client_part": _txt(x.get("client_part"), 120),
                      "hsn": _txt(x.get("hsn"), 20) or HSN_DEFAULT, "qty": qty, "rate": rate, "delivery": _txt(x.get("delivery"), 40),
                      "stock_then": inf.get("stock"), "cost_then": (inf.get("last_cost") or {}).get("rate"),
                      "last_rate_then": (inf.get("last_sold_party") or {}).get("rate")})
    disc = _dec(data.get("disc_pct") or 0, "Discount %", Decimal(0), Decimal(100))
    freight = _dec(data.get("freight") or 0, "Freight", Decimal(0), MAX_RATE)
    gst_on = data.get("gst_on") is not False
    sub = sum((ln["qty"] * (ln["rate"] or 0) for ln in lines), Decimal(0))
    net = sub - sub * disc / 100
    total = net + (net * GST_DEFAULT / 100 if gst_on else 0) + freight
    head = {"party": party, "city": _txt(data.get("city"), 80), "quote_date": qd, "valid_until": valid,
            "ref": _txt(data.get("ref"), 80), "pay_terms": _txt(data.get("pay_terms"), 120),
            "price_terms": _txt(data.get("price_terms"), 120), "freight_terms": _txt(data.get("freight_terms"), 120),
            "disc_pct": disc, "gst_on": gst_on, "freight": freight, "subtotal": sub.quantize(Decimal("0.01")),
            "total": total.quantize(Decimal("0.01")), "source": _txt(data.get("source"), 120)}
    return head, lines


def _remember(conn, head: dict, lines: list[dict]) -> None:
    """The client's terms and their own part no. for our SKUs: filled in on the next quotation for this client."""
    pk = party_key(head["party"])
    conn.execute("""INSERT INTO quote_party_terms (party_key, party, city, pay_terms, price_terms, freight_terms)
                    VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (party_key) DO UPDATE SET party = EXCLUDED.party,
                    city = EXCLUDED.city, pay_terms = EXCLUDED.pay_terms, price_terms = EXCLUDED.price_terms,
                    freight_terms = EXCLUDED.freight_terms, updated_at = now()""",
                 (pk, head["party"], head["city"], head["pay_terms"], head["price_terms"], head["freight_terms"]))
    for ln in lines:
        if ln["client_part"] and ln["client_part"].upper() != ln["part_number"].upper():
            conn.execute("""INSERT INTO quote_client_parts (party_key, sku, client_part) VALUES (%s, %s, %s)
                            ON CONFLICT (party_key, sku) DO UPDATE SET client_part = EXCLUDED.client_part, updated_at = now()""",
                         (pk, ln["sku"], ln["client_part"]))


def _insert_lines(conn, qid: int, lines: list[dict]) -> None:
    with conn.cursor() as cur:
        cur.executemany("""INSERT INTO quotation_lines (quotation_id, line_no, sku, part_number, description, make, client_part,
                               hsn, qty, rate, delivery, stock_then, cost_then, last_rate_then)
                           VALUES (%(qid)s, %(line_no)s, %(sku)s, %(part_number)s, %(description)s, %(make)s, %(client_part)s,
                               %(hsn)s, %(qty)s, %(rate)s, %(delivery)s, %(stock_then)s, %(cost_then)s, %(last_rate_then)s)""",
                        [{**ln, "qid": qid} for ln in lines])


HEAD_COLS = ("party", "city", "quote_date", "valid_until", "ref", "pay_terms", "price_terms", "freight_terms", "disc_pct",
             "gst_on", "freight", "subtotal", "total", "source")


def save(conn, data: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    """Save a quotation. New: it gets the next number of its financial year NOW (whoever saves first gets the lower
    number). The same request_id again = the same quotation (a double click / retry never makes two).
    With "id": a draft is changed (its number stays); only its maker or an admin may change it."""
    u = user or {}
    uname = str(u.get("username") or "")[:60]
    head, lines = _check(conn, data)
    qid = data.get("id")
    if qid:
        old = conn.execute("SELECT * FROM quotations WHERE id = %s", (int(qid),)).fetchone()
        conn.commit()
        if not old:
            raise QuoteError("This quotation no longer exists.", 404)
        if old["status"] != "draft":
            raise QuoteError(f"{old['quote_no']} is {old['status']}: it can't be changed.", 409)
        if u.get("role") != "admin" and old["created_by"] and old["created_by"] != uname:
            raise QuoteError(f"{old['quote_no']} was made by {old['created_by']}: only they or an admin can change it.", 403)
        with conn.transaction():
            conn.execute(f"UPDATE quotations SET {', '.join(c + ' = %s' for c in HEAD_COLS)}, updated_by = %s, updated_at = now() "
                         "WHERE id = %s", [head[c] for c in HEAD_COLS] + [uname, old["id"]])
            conn.execute("DELETE FROM quotation_lines WHERE quotation_id = %s", (old["id"],))
            _insert_lines(conn, old["id"], lines)
            conn.execute("INSERT INTO quotation_events (quotation_id, username, action, detail) VALUES (%s, %s, 'changed', %s)",
                         (old["id"], uname, f"{len(lines)} items, total {_n(head['total'])}"))
            _remember(conn, head, lines)
        return {"status": "ok", "quotation": get(conn, old["id"])}
    try:
        rid = str(uuid.UUID(str(data.get("request_id"))))
    except ValueError:
        raise QuoteError("Missing request id: reload the page.") from None
    have = conn.execute("SELECT id FROM quotations WHERE request_id = %s", (rid,)).fetchone()
    conn.commit()
    if have:
        old = get(conn, have["id"])
        # the same id with OTHER content: the same unsaved form open in two tabs. Never answer with the other one.
        if (party_key(old["party"]) != party_key(head["party"]) or
                [(ln["sku"], Decimal(str(ln["qty"]))) for ln in old["lines"]] != [(ln["sku"], ln["qty"]) for ln in lines]):
            raise QuoteError(f"This form was already saved as {old['quote_no']} ({old['party']}), probably in another tab. "
                             "Nothing was saved now. Press Save again: it is saved as a new quotation.", 409, "request_reused")
        return {"status": "ok", "quotation": old, "already": True}
    # the series of the day it is SAVED (the user's rule: AEE/Q/26-27/...): a back-dated quotation never takes a
    # number of an older year (the old sheet's AEE/Q/25-26/1 ... 8199)
    fy = fy_of(date.today())
    with conn.transaction():
        # the counter row stays locked until this save commits: a second save waits, then takes the next number
        seq = conn.execute("""INSERT INTO quote_counters (fy, last) VALUES (%s, 1)
                              ON CONFLICT (fy) DO UPDATE SET last = quote_counters.last + 1 RETURNING last""", (fy,)).fetchone()["last"]
        qid = conn.execute(f"""INSERT INTO quotations (request_id, quote_no, fy, seq, {', '.join(HEAD_COLS)}, created_by, updated_by)
                               VALUES (%s, %s, %s, %s, {', '.join(['%s'] * len(HEAD_COLS))}, %s, %s) RETURNING id""",
                           [rid, quote_no(fy, seq), fy, seq] + [head[c] for c in HEAD_COLS] + [uname, uname]).fetchone()["id"]
        _insert_lines(conn, qid, lines)
        conn.execute("INSERT INTO quotation_events (quotation_id, username, action, detail) VALUES (%s, %s, 'created', %s)",
                     (qid, uname, f"{len(lines)} items, total {_n(head['total'])}"))
        _remember(conn, head, lines)
    return {"status": "ok", "quotation": get(conn, qid)}


def _q_out(r, lines=None) -> dict[str, Any]:
    out = {"id": r["id"], "quote_no": r["quote_no"], "status": r["status"], "party": r["party"], "city": r["city"],
           "quote_date": r["quote_date"].isoformat(), "valid_until": r["valid_until"].isoformat() if r["valid_until"] else None,
           "ref": r["ref"], "pay_terms": r["pay_terms"], "price_terms": r["price_terms"], "freight_terms": r["freight_terms"],
           "disc_pct": _n(r["disc_pct"]), "gst_on": r["gst_on"], "freight": _n(r["freight"]), "subtotal": _n(r["subtotal"]),
           "total": _n(r["total"]), "source": r["source"], "created_by": r["created_by"],
           "created_at": r["created_at"].astimezone().isoformat(), "updated_by": r["updated_by"],
           "updated_at": r["updated_at"].astimezone().isoformat()}
    if lines is not None:
        out["lines"] = [{"line_no": ln["line_no"], "sku": ln["sku"], "part_number": ln["part_number"], "description": ln["description"],
                         "make": ln["make"], "client_part": ln["client_part"], "hsn": ln["hsn"], "qty": _n(ln["qty"]),
                         "rate": _n(ln["rate"]), "delivery": ln["delivery"], "stock_then": _n(ln["stock_then"]),
                         "cost_then": _n(ln["cost_then"]), "last_rate_then": _n(ln["last_rate_then"])} for ln in lines]
    return out


def get(conn, qid: int) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM quotations WHERE id = %s", (qid,)).fetchone()
    if not r:
        conn.commit()
        raise QuoteError("No such quotation.", 404)
    lines = conn.execute("SELECT * FROM quotation_lines WHERE quotation_id = %s ORDER BY line_no", (qid,)).fetchall()
    ev = conn.execute("SELECT at, username, action, detail FROM quotation_events WHERE quotation_id = %s ORDER BY id", (qid,)).fetchall()
    conn.commit()
    out = _q_out(r, lines)
    out["events"] = [{"at": e["at"].astimezone().isoformat(), "username": e["username"], "action": e["action"],
                      "detail": e["detail"]} for e in ev]
    return out


_NOT_ALNUM = re.compile(r"[^0-9A-Z]")


def register(conn, q: str = "", status: str = "", days: int | None = None, limit: int = 200) -> dict[str, Any]:
    """Every quotation, the newest first. q finds the quote no., the client, the client's ref, or any SKU / part no. /
    client part no. inside a quotation (the matching lines are listed)."""
    where, args = ["true"], []
    q = _txt(q, 80)
    if status:
        where.append("q.status = %s")
        args.append(status)
    if days:
        where.append("q.quote_date >= %s")
        args.append(date.today() - timedelta(days=days))
    norm = _NOT_ALNUM.sub("", q.upper())
    if q:
        like = f"%{q}%"
        where.append("""(q.quote_no ILIKE %s OR q.party ILIKE %s OR q.ref ILIKE %s OR EXISTS (SELECT 1 FROM quotation_lines l
                         WHERE l.quotation_id = q.id AND (l.sku ILIKE %s OR l.part_number ILIKE %s OR l.client_part ILIKE %s
                         OR (%s <> '' AND regexp_replace(upper(l.part_number || ' ' || l.client_part), '[^0-9A-Z]', '', 'g') LIKE %s))))""")
        args += [like, like, like, like, like, like, norm, f"%{norm}%"]
    rows = conn.execute(f"""SELECT q.*, (SELECT count(*) FROM quotation_lines l WHERE l.quotation_id = q.id) AS items
                            FROM quotations q WHERE {' AND '.join(where)} ORDER BY q.quote_date DESC, q.id DESC LIMIT %s""",
                        args + [limit]).fetchall()
    hits: dict[int, list] = {}
    if q and rows:
        for ln in conn.execute("""SELECT quotation_id, sku, part_number, client_part, qty, rate FROM quotation_lines
                                  WHERE quotation_id = ANY(%s) ORDER BY line_no""", ([r["id"] for r in rows],)).fetchall():
            hay = " ".join([ln["sku"], ln["part_number"], ln["client_part"]]).upper()
            if q.upper() in hay or (norm and norm in _NOT_ALNUM.sub("", hay)):
                hits.setdefault(ln["quotation_id"], []).append({"sku": ln["sku"], "part_number": ln["client_part"] or ln["part_number"],
                                                                "qty": _n(ln["qty"]), "rate": _n(ln["rate"])})
    conn.commit()
    return {"quotations": [{**_q_out(r), "items": r["items"], "hits": hits.get(r["id"], [])[:5]} for r in rows],
            "next_no": next_number(conn)}


def party_info(conn, party: str, skus: list[str] | None = None) -> dict[str, Any]:
    """What the platform remembers for this client: terms, city, and their part no. for these SKUs."""
    pk = party_key(party or "")
    t = conn.execute("SELECT * FROM quote_party_terms WHERE party_key = %s", (pk,)).fetchone() if pk else None
    parts = {}
    if pk and skus:
        parts = {r["sku"]: r["client_part"] for r in conn.execute(
            "SELECT sku, client_part FROM quote_client_parts WHERE party_key = %s AND sku = ANY(%s)",
            (pk, [s.upper() for s in skus])).fetchall()}
    conn.commit()
    return {"terms": {k: t[k] for k in ("city", "pay_terms", "price_terms", "freight_terms")} if t else None,
            "client_parts": parts}
