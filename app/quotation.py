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
                  extra->>'LOCATION' AS location, is_active FROM products WHERE upper(sku) = ANY(%s)
           ORDER BY upper(sku), is_active DESC, id DESC""",
        (keys,)).fetchall()}
    stock = stock_for(conn, keys)
    conn.commit()
    from app.price_list import for_party
    plist = for_party(conn, party, keys)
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
            "in_list": bool(p.get("is_active")),          # false: not (or no longer) in the item list: can't be saved

            "last_sold_party": {"rate": _n(to_party["unit_price"]), "date": _d(to_party["order_date"]),
                                "order": to_party["order_number"], "qty": _n(to_party["ordered_qty"])} if to_party else None,
            "last_sold_any": {"rate": _n(anyone["unit_price"]), "date": _d(anyone["order_date"]), "customer": anyone["customer"],
                              "order": anyone["order_number"]} if anyone else None,
            "times_sold": len(mine),
            "price_list": plist.get(k),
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
        cpart = _txt(x.get("client_part"), 120)
        if not sku:
            # a "no SKU" line (2026-12-02, the user's wish): the client asked for it, we have no product for it (yet).
            # It stays on the quotation as the client wrote it; a product can be linked to it later (link_candidates).
            desc = _txt(x.get("description"), 300)
            if not cpart and not desc:
                raise QuoteError(f"Line {i}: no SKU, no client part no. and no description. Type one, or remove the line.")
            what = cpart or desc[:30]
            qty = _dec(x.get("qty"), f"Line {i} ({what}): qty", Decimal("0.001"), MAX_QTY)
            rate = _dec(x.get("rate"), f"Line {i} ({what}): rate", Decimal(0), MAX_RATE, blank_ok=True)
            lines.append({"line_no": i, "sku": "", "part_number": "", "description": desc, "make": "", "client_part": cpart,
                          "hsn": _txt(x.get("hsn"), 20) or HSN_DEFAULT, "qty": qty, "rate": rate, "delivery": _txt(x.get("delivery"), 40),
                          "stock_then": None, "cost_then": None, "last_rate_then": None})
            continue
        p = prods.get(sku)
        if p is None:
            raise QuoteError(f"Line {i}: {sku} is not in the item list.")
        qty = _dec(x.get("qty"), f"Line {i} ({sku}): qty", Decimal("0.001"), MAX_QTY)
        rate = _dec(x.get("rate"), f"Line {i} ({sku}): rate", Decimal(0), MAX_RATE, blank_ok=True)
        inf = info.get(sku, {})
        # the description as on the quotation (a line linked later keeps the client's words); none sent = the item list's
        lines.append({"line_no": i, "sku": sku, "part_number": p["part_number"] or "",
                      "description": _txt(x.get("description"), 300) or p["description"] or "",
                      "make": p["make"] or "", "client_part": cpart,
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
        if ln["sku"] and ln["client_part"] and ln["client_part"].upper() != ln["part_number"].upper():
            conn.execute("""INSERT INTO quote_client_parts (party_key, sku, client_part) VALUES (%s, %s, %s)
                            ON CONFLICT (party_key, sku) DO UPDATE SET client_part = EXCLUDED.client_part, updated_at = now()""",
                         (pk, ln["sku"], ln["client_part"]))
    # AEE Agent: a prefix / suffix around our part no. in the client's part no. is an example for a rule
    from app import aee_agent
    aee_agent.learn(conn, head["party"], [{"alias": ln["client_part"], "sku": ln["sku"]} for ln in lines if ln["sku"] and ln["client_part"]],
                    memory=False)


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
    ts = lambda k: r[k].astimezone().isoformat() if r.get(k) else None  # noqa: E731
    out.update({"submitted_at": ts("submitted_at"), "submitted_by": r.get("submitted_by", ""), "approved_at": ts("approved_at"),
                "approved_by": r.get("approved_by", ""), "approval_note": r.get("approval_note", ""),
                "returned_note": r.get("returned_note", ""), "sent_at": ts("sent_at"), "sent_by": r.get("sent_by", ""),
                "sent_via": r.get("sent_via", ""), "client_phone": r.get("client_phone", ""), "client_email": r.get("client_email", ""),
                "expired": r["status"] in ("approved", "sent") and r["valid_until"] is not None and r["valid_until"] < date.today(),
                "won_at": ts("won_at"), "won_by": r.get("won_by", ""), "won_order_no": r.get("won_order_no", ""),
                "lost_at": ts("lost_at"), "lost_by": r.get("lost_by", ""), "lost_reason": r.get("lost_reason", ""),
                "lost_note": r.get("lost_note", ""), "lost_rate": _n(r.get("lost_rate")), "followup_at": ts("followup_at"),
                "followups": r.get("followups") or 0, "followup_note": r.get("followup_note", ""),
                "legacy_status": r.get("legacy_status", "")})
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
    orders = conn.execute("""SELECT o.id, o.order_number, o.po_number, o.status, o.order_date,
                                    coalesce(sum(l.received_qty * l.unit_price), 0) AS total
                             FROM orders o LEFT JOIN order_lines l ON l.order_id = o.id
                             WHERE o.quote_id = %s GROUP BY o.id ORDER BY o.id""", (qid,)).fetchall()
    conn.commit()
    out = _q_out(r, lines)
    out["orders"] = [{"id": o["id"], "order_number": o["order_number"] or "", "po_number": o["po_number"], "status": o["status"],
                      "order_date": o["order_date"].isoformat() if o["order_date"] else None, "total": _n(o["total"])} for o in orders]
    out["events"] = [{"at": e["at"].astimezone().isoformat(), "username": e["username"], "action": e["action"],
                      "detail": e["detail"]} for e in ev]
    return out


_NOT_ALNUM = re.compile(r"[^0-9A-Z]")


def register(conn, q: str = "", status: str = "", days: int | None = None, limit: int = 200) -> dict[str, Any]:
    """Every quotation, the newest first. q finds the quote no., the client, the client's ref, or any SKU / part no. /
    client part no. inside a quotation (the matching lines are listed)."""
    where, args = ["true"], []
    q = _txt(q, 80)
    if status == "expired":
        where.append("q.status IN ('approved', 'sent') AND q.valid_until < (now() AT TIME ZONE 'Asia/Kolkata')::date")
    elif status == "open":                   # with the client, no result yet, still valid
        where.append("q.status IN ('approved', 'sent') AND (q.valid_until IS NULL OR q.valid_until >= (now() AT TIME ZONE 'Asia/Kolkata')::date)")
    elif status:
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
    linkable = linkable_ids(conn, [r["id"] for r in rows if r["status"] != "old"])
    return {"quotations": [{**_q_out(r), "items": r["items"], "hits": hits.get(r["id"], [])[:5], "linkable": r["id"] in linkable}
                           for r in rows],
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
    return {"terms": {k: t.get(k, "") for k in ("city", "pay_terms", "price_terms", "freight_terms", "phone", "email")} if t else None,
            "client_parts": parts}


def client_part_skus(conn, party: str, parts: list[str]) -> dict[str, dict[str, Any]]:
    """Our SKU for a client's own part numbers, as remembered from saved quotations (spaces, dashes, dots and capitals
    don't count). This client's first; another client's only when that part no. points to ONE SKU."""
    norm = {p: _NOT_ALNUM.sub("", p.upper()) for p in parts if p and p.strip()}
    keys = sorted({n for n in norm.values() if n})
    if not keys:
        return {}
    rows = conn.execute("""SELECT party_key, sku, n FROM (
                               SELECT party_key, upper(sku) AS sku, regexp_replace(upper(client_part), '[^0-9A-Z]', '', 'g') AS n
                               FROM quote_client_parts
                               UNION SELECT party_key, upper(sku), regexp_replace(upper(client_part), '[^0-9A-Z]', '', 'g')
                               FROM price_list WHERE client_part <> ''
                               UNION SELECT party_key, upper(sku), alias_norm FROM part_aliases) x WHERE n = ANY(%s)""",
                        (keys,)).fetchall()
    conn.commit()
    pk = party_key(party or "")
    mine: dict[str, str] = {}
    anyone: dict[str, set] = {}
    for r in rows:
        if pk and r["party_key"] == pk:
            mine[r["n"]] = r["sku"]
        anyone.setdefault(r["n"], set()).add(r["sku"])
    out: dict[str, dict[str, Any]] = {}
    for p, n in norm.items():
        if n in mine:
            out[p] = {"sku": mine[n], "this_client": True}
        elif len(anyone.get(n, ())) == 1:
            out[p] = {"sku": next(iter(anyone[n])), "this_client": False}
    return out


# ---------------------------------------------------------------- "no SKU" lines: a product added later (2026-12-02)
MIN_LINK_LEN = 4          # a client part no. shorter than this (after cleaning) is never matched: too many false hits
_NORM_SQL = "regexp_replace(upper({}), '[^0-9A-Z]', '', 'g')"


def link_candidates(conn, party: str, parts: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Read-only. For the client part numbers of "no SKU" lines: the products of our item list that are now there for
    them. Matched by our Part No (spaces, dashes, dots and capitals don't count), or by the client part no. remembered
    from an earlier quotation / price list. Nothing is changed here: the user links them with one click (link_lines)."""
    norm = {p: _NOT_ALNUM.sub("", p.upper()) for p in parts if p and p.strip()}
    keys = sorted({n for n in norm.values() if len(n) >= MIN_LINK_LEN})
    if not keys:
        return {}
    prods = conn.execute(f"""SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra->>'MAKE' AS make,
                                    {_NORM_SQL.format('part_number')} AS n
                             FROM products WHERE is_active AND sku <> '' AND {_NORM_SQL.format('part_number')} = ANY(%s)
                             ORDER BY upper(sku), id DESC""", (keys,)).fetchall()
    conn.commit()
    known = client_part_skus(conn, party, [p for p, n in norm.items() if n in keys])
    extra = sorted({k["sku"] for k in known.values()} - {r["sku"] for r in prods})
    more = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra->>'MAKE' AS make FROM products
           WHERE is_active AND upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC""", (extra,)).fetchall()} if extra else {}
    conn.commit()
    by_sku = {r["sku"]: r for r in prods} | more
    out: dict[str, list[dict[str, Any]]] = {}
    for p, n in norm.items():
        if n not in keys:
            continue
        c = [{"sku": r["sku"], "part_number": r["part_number"] or "", "description": r["description"] or "", "make": r["make"] or "",
              "via": "part no."} for r in prods if r["n"] == n]
        k = known.get(p)
        if k and k["sku"] in by_sku and k["sku"] not in {x["sku"] for x in c}:
            r = by_sku[k["sku"]]
            c.append({"sku": r["sku"], "part_number": r["part_number"] or "", "description": r["description"] or "", "make": r["make"] or "",
                      "via": "chosen before for this client" if k["this_client"] else "chosen before for another client"})
        if c:
            out[p] = c
    return out


def linkable_ids(conn, ids: list[int]) -> set[int]:
    """The quotations (of these) with a "no SKU" line whose client part no. is now a Part No in our item list."""
    if not ids:
        return set()
    rows = conn.execute(f"""SELECT DISTINCT l.quotation_id FROM quotation_lines l JOIN quotations q ON q.id = l.quotation_id
                            JOIN products p ON p.is_active AND p.sku <> ''
                                 AND {_NORM_SQL.format('p.part_number')} = {_NORM_SQL.format('l.client_part')}
                            WHERE l.quotation_id = ANY(%s) AND l.sku = '' AND q.status <> 'old'
                              AND length({_NORM_SQL.format('l.client_part')}) >= %s""", (ids, MIN_LINK_LEN)).fetchall()
    conn.commit()
    return {r["quotation_id"] for r in rows}


def link_lines(conn, qid: int, user: dict[str, Any] | None, links: list[dict[str, Any]]) -> dict[str, Any]:
    """Our product for "no SKU" lines of a quotation that is no longer a draft (a draft is changed on screen and saved).
    Only the SKU, our part no. and the make are filled in: the client part no., description, qty and rate stay as the
    client got them (the user's rule). The client part no. is remembered for this client's next quotation."""
    uname, admin = _who(user)
    old = _load(conn, qid)
    if old["status"] == "old":
        raise QuoteError(f"{old['quote_no']} is an imported old quotation: it is read-only.", 409)
    if old["status"] == "draft":
        raise QuoteError(f"{old['quote_no']} is a draft: pick the product on screen, then Save.", 409)
    _mine_or_admin(old, uname, admin, "change")
    if not links:
        raise QuoteError("Nothing to link.")
    lines = {r["line_no"]: r for r in conn.execute("SELECT line_no, sku, client_part, description FROM quotation_lines WHERE quotation_id = %s",
                                                    (qid,)).fetchall()}
    skus = sorted({str(x.get("sku") or "").strip().upper() for x in links})
    prods = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra->>'MAKE' AS make FROM products
           WHERE is_active AND upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC""", (skus,)).fetchall()}
    conn.commit()
    todo = []
    for x in links:
        n, sku = int(x.get("line_no") or 0), str(x.get("sku") or "").strip().upper()
        ln = lines.get(n)
        if not ln:
            raise QuoteError(f"{old['quote_no']} has no line {n}.", 404)
        if ln["sku"]:
            raise QuoteError(f"Line {n} already has our product {ln['sku']}.", 409)
        if sku not in prods:
            raise QuoteError(f"Line {n}: {sku or 'no SKU'} is not in the item list.")
        todo.append((n, ln, prods[sku]))
    pk = party_key(old["party"])
    with conn.transaction():
        for n, ln, p in todo:
            done = conn.execute("""UPDATE quotation_lines SET sku = %s, part_number = %s, make = %s,
                                   description = CASE WHEN description = '' THEN %s ELSE description END
                                   WHERE quotation_id = %s AND line_no = %s AND sku = ''""",
                                (p["sku"], p["part_number"] or "", p["make"] or "", p["description"] or "", qid, n)).rowcount
            if not done:                              # someone else linked it a moment ago: nothing is changed
                raise QuoteError(f"Line {n} was just linked by someone else. Open {old['quote_no']} again.", 409)
            if ln["client_part"] and ln["client_part"].upper() != (p["part_number"] or "").upper():
                conn.execute("""INSERT INTO quote_client_parts (party_key, sku, client_part) VALUES (%s, %s, %s)
                                ON CONFLICT (party_key, sku) DO UPDATE SET client_part = EXCLUDED.client_part, updated_at = now()""",
                             (pk, p["sku"], ln["client_part"]))
        from app import aee_agent
        aee_agent.learn(conn, old["party"], [{"alias": ln["client_part"], "sku": p["sku"]} for n, ln, p in todo if ln["client_part"]],
                        uname, memory=False)
        _event(conn, qid, uname, "products linked", "; ".join(f"line {n} {ln['client_part'] or ln['description'][:30]} → {p['sku']}"
                                                             for n, ln, p in todo))
    return {"status": "ok", "quotation": get(conn, qid), "linked": len(todo)}


# ================================================================ approval and sending (step 2)
SEND_VIA = ("whatsapp", "email", "other")


def _load(conn, qid: int):
    r = conn.execute("SELECT * FROM quotations WHERE id = %s", (qid,)).fetchone()
    conn.commit()
    if not r:
        raise QuoteError("No such quotation.", 404)
    return r


def _event(conn, qid: int, uname: str, action: str, detail: str = "") -> None:
    conn.execute("INSERT INTO quotation_events (quotation_id, username, action, detail) VALUES (%s, %s, %s, %s)",
                 (qid, uname, action, detail[:500]))


def _who(user: dict[str, Any] | None) -> tuple[str, bool]:
    u = user or {}
    return str(u.get("username") or "")[:60], u.get("role") == "admin"


def _mine_or_admin(old, uname: str, admin: bool, what: str) -> None:
    if not admin and old["created_by"] and old["created_by"] != uname:
        raise QuoteError(f"{old['quote_no']} was made by {old['created_by']}: only they or an admin can {what} it.", 403)


def below_cost(conn, qid: int) -> list[dict[str, Any]]:
    """Lines quoted below the purchase cost (the cost the platform knows now; else the one known when saved)."""
    q = conn.execute("SELECT party FROM quotations WHERE id = %s", (qid,)).fetchone()
    lines = conn.execute("SELECT line_no, sku, rate, cost_then FROM quotation_lines WHERE quotation_id = %s ORDER BY line_no",
                         (qid,)).fetchall()
    conn.commit()
    now = suggest(conn, q["party"] if q else "", [ln["sku"] for ln in lines])["items"] if lines else {}
    out = []
    for ln in lines:
        c = (now.get(ln["sku"], {}).get("last_cost") or {}).get("rate")
        cost = Decimal(str(c)) if c is not None else ln["cost_then"]
        if ln["rate"] is not None and cost is not None and ln["rate"] < cost:
            out.append({"line_no": ln["line_no"], "sku": ln["sku"], "rate": _n(ln["rate"]), "cost": _n(cost)})
    return out


def submit(conn, qid: int, user: dict[str, Any] | None) -> dict[str, Any]:
    """Draft -> pending: sent to the admin for approval. Every line of OUR items needs a rate; a "no SKU" line may stay
    without one (printed 0.00: not quoted), but at least one line must have a rate."""
    uname, admin = _who(user)
    old = _load(conn, qid)
    if old["status"] != "draft":
        raise QuoteError(f"{old['quote_no']} is {old['status']}, not a draft.", 409)
    _mine_or_admin(old, uname, admin, "send")
    rows = conn.execute("SELECT line_no, sku, rate FROM quotation_lines WHERE quotation_id = %s ORDER BY line_no", (qid,)).fetchall()
    conn.commit()
    missing = [r["line_no"] for r in rows if r["sku"] and not (r["rate"] and r["rate"] > 0)]
    if missing:
        raise QuoteError(f"Type the rate of line{'s' if len(missing) > 1 else ''} {', '.join(map(str, missing))} first.")
    if not any(r["rate"] and r["rate"] > 0 for r in rows):
        raise QuoteError("No line has a rate: type at least one rate first.")
    with conn.transaction():
        conn.execute("""UPDATE quotations SET status = 'pending', submitted_at = now(), submitted_by = %s, returned_note = '',
                        updated_at = now() WHERE id = %s""", (uname, qid))
        _event(conn, qid, uname, "sent for approval")
    return {"status": "ok", "quotation": get(conn, qid)}


def approve(conn, qid: int, user: dict[str, Any] | None, note: str = "", to_price_list: bool = False) -> dict[str, Any]:
    """Admin: pending -> approved. A line below cost needs the admin's note (why)."""
    uname, admin = _who(user)
    if not admin:
        raise QuoteError("Only an admin can approve quotations.", 403)
    old = _load(conn, qid)
    if old["status"] != "pending":
        raise QuoteError(f"{old['quote_no']} is {old['status']}: only a quotation waiting for approval can be approved.", 409)
    note = _txt(note, 300)
    low = below_cost(conn, qid)
    if low and not note:
        raise QuoteError("Below purchase cost: " + "; ".join(f"line {x['line_no']} {x['sku']} at {x['rate']} (cost {x['cost']})" for x in low)
                         + ". Write why in the note to approve it anyway.", 422, "below_cost")
    with conn.transaction():
        conn.execute("""UPDATE quotations SET status = 'approved', approved_at = now(), approved_by = %s, approval_note = %s,
                        updated_at = now() WHERE id = %s""", (uname, note, qid))
        _event(conn, qid, uname, "approved", note + (f" (below cost: {len(low)} line{'s' if len(low) > 1 else ''})" if low else ""))
    out = {"status": "ok", "quotation": get(conn, qid)}
    if to_price_list:
        from app import price_list
        rows = [{"sku": ln["sku"], "rate": ln["rate"], "client_part": ln["client_part"]} for ln in conn.execute(
            "SELECT sku, rate, client_part FROM quotation_lines WHERE quotation_id = %s AND rate > 0 AND sku <> '' ORDER BY line_no",
            (qid,)).fetchall()]
        # a rate imported from the client's own list (Excel) and still valid is their contract: a quotation doesn't change it
        contract = {x["sku"] for x in conn.execute(
            """SELECT sku FROM price_list WHERE party_key = %s AND source LIKE 'Excel:%%'
               AND (valid_until IS NULL OR valid_until >= (now() AT TIME ZONE 'Asia/Kolkata')::date)""", (party_key(old["party"]),)).fetchall()}
        conn.commit()
        kept = [x["sku"] for x in rows if x["sku"].upper() in contract]
        rows = [x for x in rows if x["sku"].upper() not in contract]
        try:
            r = price_list.save(conn, old["party"], rows, user, f"approved {old['quote_no']}") if rows else                 {"status": "ok", "saved": 0, "changed": 0, "same": 0, "party": old["party"]}
            r["kept"] = kept
            out["price_list"] = r
            with conn.transaction():
                _event(conn, qid, uname, "rates saved to price list", f"{r['saved']} rate{'s' if r['saved'] != 1 else ''} ({r['changed']} changed)"
                       + (f"; kept the client's imported rate for {', '.join(kept)}" if kept else ""))
            out["quotation"] = get(conn, qid)
        except price_list.PriceListError as exc:
            conn.rollback()
            out["warning"] = f"Approved, but the rates were not saved to the price list: {exc}"
    return out


def return_draft(conn, qid: int, user: dict[str, Any] | None, note: str) -> dict[str, Any]:
    """Admin: pending -> draft, with what to change."""
    uname, admin = _who(user)
    if not admin:
        raise QuoteError("Only an admin can return quotations.", 403)
    old = _load(conn, qid)
    if old["status"] != "pending":
        raise QuoteError(f"{old['quote_no']} is {old['status']}: only a quotation waiting for approval can be returned.", 409)
    note = _txt(note, 300)
    if not note:
        raise QuoteError("Write what should be changed.")
    with conn.transaction():
        conn.execute("UPDATE quotations SET status = 'draft', returned_note = %s, updated_at = now() WHERE id = %s", (note, qid))
        _event(conn, qid, uname, "returned for changes", note)
    return {"status": "ok", "quotation": get(conn, qid)}


def mark_sent(conn, qid: int, user: dict[str, Any] | None, via: str, phone: str = "", email: str = "") -> dict[str, Any]:
    """Approved -> sent (also sent again later: the latest way is kept). The client's phone / email are remembered."""
    uname, admin = _who(user)
    old = _load(conn, qid)
    if old["status"] not in ("approved", "sent"):
        raise QuoteError(f"{old['quote_no']} is {old['status']}: it must be approved before it goes to the client.", 409)
    _mine_or_admin(old, uname, admin, "send")
    if via not in SEND_VIA:
        raise QuoteError("Sent how? WhatsApp, email or other.")
    phone, email = _txt(phone, 40), _txt(email, 120)
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise QuoteError("The email address does not look right.")
    with conn.transaction():
        conn.execute("""UPDATE quotations SET status = 'sent', sent_at = now(), sent_by = %s, sent_via = %s,
                        client_phone = CASE WHEN %s <> '' THEN %s ELSE client_phone END,
                        client_email = CASE WHEN %s <> '' THEN %s ELSE client_email END, updated_at = now() WHERE id = %s""",
                     (uname, via, phone, phone, email, email, qid))
        pk = party_key(old["party"])
        conn.execute("""INSERT INTO quote_party_terms (party_key, party, phone, email) VALUES (%s, %s, %s, %s)
                        ON CONFLICT (party_key) DO UPDATE SET phone = CASE WHEN EXCLUDED.phone <> '' THEN EXCLUDED.phone ELSE quote_party_terms.phone END,
                        email = CASE WHEN EXCLUDED.email <> '' THEN EXCLUDED.email ELSE quote_party_terms.email END""",
                     (pk, old["party"], phone, email))
        _event(conn, qid, uname, "sent again" if old["status"] == "sent" else "sent to client", f"{via} {phone or email}".strip())
    return {"status": "ok", "quotation": get(conn, qid)}


def waiting_count(conn) -> int:
    n = conn.execute("SELECT count(*) AS n FROM quotations WHERE status = 'pending'").fetchone()["n"]
    conn.commit()
    return n


# ---------------------------------------------------------------- the PDF (the AEE quotation layout)
# ================================================================ the result: won / lost, follow-up, win rate (step 3)
LOST_REASONS = ("Price high", "Delivery time", "Client chose another make", "No reply from client", "Requirement cancelled", "Other")
WITH_CLIENT = ("approved", "sent")          # out to the client, no result yet
FOLLOWUP_DAYS = 3


def check_for_order(conn, qid: int) -> dict[str, Any]:
    """Before an order is punched from this quotation: it must be approved (sent / won is fine: a second PO happens)."""
    q = _load(conn, qid)
    if q["status"] == "lost":
        raise QuoteError(f"{q['quote_no']} is marked Lost. An admin can Reopen it first, then punch the order from it.", 409)
    if q["status"] not in WITH_CLIENT + ("won",):
        raise QuoteError(f"{q['quote_no']} is not approved yet ({q['status']}): an order can be punched only from an approved quotation.", 409)
    return q


def _won(conn, q, uname: str, order_no: str, detail: str) -> None:
    """Inside a transaction: the first order makes it Won; later orders are only written in its history."""
    if q["status"] in WITH_CLIENT:
        conn.execute("""UPDATE quotations SET status = 'won', won_at = now(), won_by = %s, won_order_no = %s, updated_at = now()
                        WHERE id = %s""", (uname, order_no, q["id"]))
        _event(conn, q["id"], uname, "won", detail)
    else:
        _event(conn, q["id"], uname, "another order", detail)


def order_sent(conn, order_id: int, uname: str = "") -> str | None:
    """An order reached Order_Log: when it was punched from a quotation, that quotation is won (once per order)."""
    o = conn.execute("SELECT id, order_number, po_number, quote_id, status FROM orders WHERE id = %s", (order_id,)).fetchone()
    conn.commit()
    if not o or not o["quote_id"] or o["status"] != "sent" or not o["order_number"]:
        return None
    with conn.transaction():
        q = conn.execute("SELECT * FROM quotations WHERE id = %s FOR UPDATE", (o["quote_id"],)).fetchone()
        if not q or q["status"] not in WITH_CLIENT + ("won",):
            return None
        done = conn.execute("""SELECT 1 FROM quotation_events WHERE quotation_id = %s AND action IN ('won', 'another order')
                               AND detail LIKE %s""", (q["id"], o["order_number"] + " %")).fetchone()
        if done:
            return q["quote_no"]
        detail = f"{o['order_number']} (PO {o['po_number']}) punched from this quotation"
        if q["status"] == "won" and q["won_order_no"] and _deleted_order(conn, q["won_order_no"]):
            # its order was deleted from Order_Log and punched again (corrected): the new order is the won one
            conn.execute("UPDATE quotations SET won_order_no = %s, updated_at = now() WHERE id = %s", (o["order_number"], q["id"]))
            _event(conn, q["id"], uname, "won", f"{detail}; {q['won_order_no']} was deleted from Order_Log")
        else:
            _won(conn, q, uname, o["order_number"], detail)
    return q["quote_no"]


def _deleted_order(conn, order_no: str) -> bool:
    """Punched here, then deleted from Order_Log (marked deleted here, or its record deleted with a copy kept: Delete
    from Google Sheet / Delete from platform), and no order punched here now carries that number."""
    r = conn.execute("""SELECT bool_or(status = 'cancelled') AS gone, bool_or(status = 'sent') AS live FROM orders
                        WHERE upper(order_number) = upper(%s)""", (order_no,)).fetchone()
    if r and r["live"]:
        return False
    if r and r["gone"]:
        return True
    return conn.execute("SELECT 1 FROM deleted_rows WHERE what = 'orders' AND upper(ref) = upper(%s) LIMIT 1",
                        (order_no,)).fetchone() is not None


def link_order(conn, qid: int, user: dict[str, Any] | None, order_no: str) -> dict[str, Any]:
    """Won by an order punched another way: the order no. must be in Order_Log (or punched here and sent)."""
    uname, admin = _who(user)
    order_no = _txt(order_no, 40).upper()
    if not order_no:
        raise QuoteError("Type the order number (e.g. AEE/ORD/740).")
    old = _load(conn, qid)
    _mine_or_admin(old, uname, admin, "change")
    if old["status"] not in WITH_CLIENT + ("won",):
        raise QuoteError(f"{old['quote_no']} is {old['status']}: only a quotation that went to the client can be won.", 409)
    here = conn.execute("SELECT id, order_number, customer, po_number, quote_id FROM orders WHERE upper(order_number) = %s AND status = 'sent'",
                        (order_no,)).fetchone()
    log = conn.execute("SELECT order_number, customer, po_number FROM order_log_lines WHERE upper(order_number) = %s LIMIT 1",
                       (order_no,)).fetchone()
    conn.commit()
    o = here or log
    if not o:
        raise QuoteError(f"{order_no} is not in Order_Log (synced copy). Check the number, or wait for the next sync.", 404)
    if here and here["quote_id"] and here["quote_id"] != qid:
        other = conn.execute("SELECT quote_no FROM quotations WHERE id = %s", (here["quote_id"],)).fetchone()
        conn.commit()
        raise QuoteError(f"{order_no} is already linked to {other['quote_no'] if other else 'another quotation'}.", 409)
    done = conn.execute("""SELECT 1 FROM quotation_events WHERE quotation_id = %s AND action IN ('won', 'another order')
                           AND detail LIKE %s""", (qid, o["order_number"] + " %")).fetchone()
    conn.commit()
    if done:
        raise QuoteError(f"{o['order_number']} is already linked to {old['quote_no']}.", 409)
    warn = "" if party_key(o["customer"] or "") == party_key(old["party"]) else f" (the order's client is {o['customer']})"
    with conn.transaction():
        q = conn.execute("SELECT * FROM quotations WHERE id = %s FOR UPDATE", (qid,)).fetchone()
        if here and not here["quote_id"]:
            conn.execute("UPDATE orders SET quote_id = %s WHERE id = %s", (qid, here["id"]))
        _won(conn, q, uname, o["order_number"], f"{o['order_number']} (PO {o['po_number']}) linked{warn}")
    out = {"status": "ok", "quotation": get(conn, qid)}
    if warn:
        out["warning"] = f"{o['order_number']} is for {o['customer']}, not {old['party']}. Linked anyway: Reopen (admin) if it was a mistake."
    return out


def mark_lost(conn, qid: int, user: dict[str, Any] | None, reason: str, note: str = "", rate: Any = None) -> dict[str, Any]:
    uname, admin = _who(user)
    old = _load(conn, qid)
    if old["status"] not in WITH_CLIENT:
        raise QuoteError(f"{old['quote_no']} is {old['status']}: only a quotation that went to the client can be lost.", 409)
    _mine_or_admin(old, uname, admin, "change")
    if reason not in LOST_REASONS:
        raise QuoteError("Choose why it was lost.")
    note = _txt(note, 300)
    if reason == "Other" and not note:
        raise QuoteError("Write why it was lost.")
    r = _dec(rate, "The competitor's rate", Decimal(0), MAX_RATE, blank_ok=True)
    with conn.transaction():
        conn.execute("""UPDATE quotations SET status = 'lost', lost_at = now(), lost_by = %s, lost_reason = %s, lost_note = %s,
                        lost_rate = %s, updated_at = now() WHERE id = %s""", (uname, reason, note, r, qid))
        _event(conn, qid, uname, "lost", "; ".join(x for x in (reason, note, f"their rate {r}" if r is not None else "") if x))
    return {"status": "ok", "quotation": get(conn, qid)}


def reopen(conn, qid: int, user: dict[str, Any] | None, note: str = "") -> dict[str, Any]:
    """Admin: a Won / Lost marked by mistake goes back to the client stage. Orders linked to it are unlinked."""
    uname, admin = _who(user)
    if not admin:
        raise QuoteError("Only an admin can reopen a quotation.", 403)
    old = _load(conn, qid)
    if old["status"] not in ("won", "lost"):
        raise QuoteError(f"{old['quote_no']} is {old['status']}: only a Won or Lost quotation can be reopened.", 409)
    back = "sent" if old["sent_at"] else "approved"
    with conn.transaction():
        n = conn.execute("UPDATE orders SET quote_id = NULL WHERE quote_id = %s", (qid,)).rowcount
        conn.execute("""UPDATE quotations SET status = %s, won_at = NULL, won_by = '', won_order_no = '', lost_at = NULL, lost_by = '',
                        lost_reason = '', lost_note = '', lost_rate = NULL, updated_at = now() WHERE id = %s""", (back, qid))
        _event(conn, qid, uname, "reopened", "; ".join(x for x in (f"was {old['status']}", _txt(note, 300),
                                                                   f"{n} order{'s' if n != 1 else ''} unlinked" if n else "") if x))
    return {"status": "ok", "quotation": get(conn, qid)}


def follow_up(conn, qid: int, user: dict[str, Any] | None, note: str = "") -> dict[str, Any]:
    """The client was asked about it: it leaves the follow-up list for 3 days. The note = what they said."""
    uname, admin = _who(user)
    old = _load(conn, qid)
    if old["status"] not in WITH_CLIENT:
        raise QuoteError(f"{old['quote_no']} is {old['status']}: no follow-up needed.", 409)
    note = _txt(note, 300)
    with conn.transaction():
        conn.execute("""UPDATE quotations SET followup_at = now(), followups = followups + 1, followup_note = %s
                        WHERE id = %s""", (note, qid))
        _event(conn, qid, uname, "followed up", note)
    return {"status": "ok", "quotation": get(conn, qid)}


_DUE = f"""q.status = 'sent' AND (coalesce(q.followup_at, q.sent_at) <= now() - interval '{FOLLOWUP_DAYS} days'
           OR (q.valid_until BETWEEN (now() AT TIME ZONE 'Asia/Kolkata')::date AND (now() AT TIME ZONE 'Asia/Kolkata')::date + 2
               AND (q.followup_at IS NULL OR (q.followup_at AT TIME ZONE 'Asia/Kolkata')::date < (now() AT TIME ZONE 'Asia/Kolkata')::date)))"""


def followups(conn, limit: int = 300) -> dict[str, Any]:
    """Sent quotations with no result yet, to ask the client about: 3 days after sending (or after the last follow-up),
    or when the validity ends within 2 days. The oldest first."""
    rows = conn.execute(f"""SELECT q.*, (SELECT count(*) FROM quotation_lines l WHERE l.quotation_id = q.id) AS items
                            FROM quotations q WHERE {_DUE} ORDER BY coalesce(q.followup_at, q.sent_at), q.id LIMIT %s""",
                        (limit,)).fetchall()
    conn.commit()
    return {"quotations": [{**_q_out(r), "items": r["items"]} for r in rows]}


def followup_count(conn) -> int:
    n = conn.execute(f"SELECT count(*) AS n FROM quotations q WHERE {_DUE}").fetchone()["n"]
    conn.commit()
    return n


def stats(conn, days: int | None = 90) -> dict[str, Any]:
    """Quotations dated in the last `days` (None = all): how many in each stage, the win rate (by count and by value,
    won / (won + lost)), why they were lost, and the same per maker."""
    since = date.today() - timedelta(days=days) if days else date(2000, 1, 1)
    rows = conn.execute("""SELECT status, created_by, total, lost_reason, valid_until, sent_at, won_at
                           FROM quotations WHERE quote_date >= %s AND status <> 'old'""", (since,)).fetchall()
    conn.commit()
    today = date.today()

    def stage(r) -> str:
        if r["status"] in WITH_CLIENT and r["valid_until"] is not None and r["valid_until"] < today:
            return "expired"
        return r["status"]

    def block(rs: list) -> dict[str, Any]:
        n: dict[str, int] = {}
        v: dict[str, Decimal] = {}
        for r in rs:
            s = stage(r)
            n[s] = n.get(s, 0) + 1
            v[s] = v.get(s, Decimal(0)) + (r["total"] or 0)
        won, lost = n.get("won", 0), n.get("lost", 0)
        wv, lv = v.get("won", Decimal(0)), v.get("lost", Decimal(0))
        return {"count": n, "value": {k: _n(x) for k, x in v.items()}, "total": len(rs),
                "win_rate": round(100 * won / (won + lost)) if won + lost else None,
                "win_rate_value": round(100 * wv / (wv + lv)) if wv + lv else None}

    out = block(rows)
    reasons: dict[str, int] = {}
    for r in rows:
        if r["status"] == "lost":
            reasons[r["lost_reason"] or "Other"] = reasons.get(r["lost_reason"] or "Other", 0) + 1
    out["lost_reasons"] = sorted(reasons.items(), key=lambda x: -x[1])
    waits = [(r["won_at"] - r["sent_at"]).days for r in rows if r["status"] == "won" and r["won_at"] and r["sent_at"]]
    out["days_to_win"] = round(sum(waits) / len(waits), 1) if waits else None
    makers: dict[str, list] = {}
    for r in rows:
        makers.setdefault(r["created_by"] or "-", []).append(r)
    out["makers"] = sorted(({"maker": k, **block(v)} for k, v in makers.items()), key=lambda x: -x["total"])
    out["days"] = days
    return out


COMPANY = {"name": "AGARWAL EARTHMOVING ENTERPRISES", "addr": "111-D KAMLA NAGAR, DELHI-110007",
           "phone": "+91-9811376055, +91-9811589195", "gst": "GSTIN: 07AALPG2743F1ZW"}
LOGO = __import__("pathlib").Path(__file__).parent / "static" / "logo.png"


def _l1(v: Any) -> str:
    """The PDF's built-in font is Latin-1: other characters become '?' (no ₹ sign is printed: numbers only)."""
    return str(v if v is not None else "").replace("₹", "Rs.").replace("–", "-").replace("—", "-").encode("latin-1", "replace").decode("latin-1")


def _money(v: Any) -> str:
    """Indian grouping, 2 decimals: 137000 -> 1,37,000.00"""
    d = Decimal(str(v or 0)).quantize(Decimal("0.01"))
    neg, d = d < 0, abs(d)
    whole, frac = f"{d:.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    while len(head) > 2:
        tail = head[-2:] + "," + tail
        head = head[:-2]
    s = (head + "," + tail if head else tail) + "." + frac
    return ("-" if neg else "") + s


def stock_text(delivery: str | None) -> str:
    """The Stock column: Ready, the days typed, else Not Ready (the user's sample quotation)."""
    d = (delivery or "").strip()
    if d.lower() in ("", "on order"):
        return "Not Ready"
    return "Ready" if d.lower() == "ready" else d


PDF_HEADS = ("SI", "SKU Code", "Client Part No", "Description", "HSN", "QTY", "Client Make", "Stock", "Unit Price", "Amount")


def pdf(conn, qid: int) -> tuple[bytes, str]:
    """The quotation as a PDF file (bytes, file name), in the layout of the user's sample (AEE/ENQ/26-27/8447, 2026-12-02):
    the logo and the company at the top, To / quotation no. / dates, the items, the totals, the terms.
    A line without a rate prints 0.00 (not quoted); a "no SKU" line has an empty SKU Code.
    Not approved yet: "DRAFT - NOT APPROVED" across the top."""
    from fpdf import FPDF
    from fpdf.fonts import FontFace
    q = get(conn, qid)
    maker = conn.execute("SELECT full_name FROM users WHERE username = %s", (q["created_by"],)).fetchone() if q["created_by"] else None
    conn.commit()
    sign = "" if q["status"] == "old" else (maker["full_name"] if maker and maker["full_name"] else q["created_by"]) or ""
    d = lambda iso: "-".join(reversed(iso.split("-"))) if iso else ""  # noqa: E731

    class Doc(FPDF):
        def header(self):                       # the thin frame around every page, as on the sample
            self.set_draw_color(190, 192, 200)
            self.set_line_width(0.3)
            self.rect(6, 6, 198, 285)

    doc = Doc(format="A4", unit="mm")
    doc.set_auto_page_break(True, margin=12)
    doc.set_margins(12, 10, 12)
    doc.add_page()
    # only a draft / waiting quotation is marked; an imported old one prints like the original (the user's wish)
    mark = "DRAFT - NOT APPROVED - DO NOT SEND" if q["status"] in ("draft", "pending") else ""
    if mark:
        doc.set_text_color(180, 35, 24)
        doc.set_font("Helvetica", "B", 11)
        doc.cell(0, 6, _l1(mark), align="C", new_x="LMARGIN", new_y="NEXT")
        doc.set_text_color(0, 0, 0)
    top = doc.get_y() + 1
    x0 = 12
    if LOGO.exists():
        doc.image(str(LOGO), x=12, y=top, w=40)
        x0 = 57
    doc.set_xy(x0, top + 1)
    doc.set_font("Helvetica", "B", 16)
    doc.cell(0, 8, COMPANY["name"], new_x="LMARGIN", new_y="NEXT")
    doc.set_font("Helvetica", "", 9.5)
    for line in (COMPANY["addr"], COMPANY["phone"], COMPANY["gst"]):
        doc.set_x(x0)
        doc.cell(0, 4.6, line, new_x="LMARGIN", new_y="NEXT")
    y = max(top + 21, doc.get_y()) + 3
    doc.set_draw_color(20, 38, 61)
    doc.set_line_width(0.6)
    doc.line(12, y, 198, y)
    doc.set_y(y + 4)
    doc.set_font("Helvetica", "B", 13)
    doc.cell(0, 7, "QUOTATION", align="C", new_x="LMARGIN", new_y="NEXT")
    doc.ln(2)
    y0 = doc.get_y()
    doc.set_font("Helvetica", "", 9.5)
    doc.cell(110, 5, "To", new_x="LMARGIN", new_y="NEXT")
    doc.set_font("Helvetica", "B", 12)
    doc.multi_cell(110, 6, _l1(q["party"]), new_x="LMARGIN", new_y="NEXT")
    if q["city"]:
        doc.set_font("Helvetica", "", 9.5)
        doc.cell(110, 5, _l1(q["city"]), new_x="LMARGIN", new_y="NEXT")
    y_left = doc.get_y()
    doc.set_y(y0)
    for k, v in (("Quotation No.:", q["quote_no"]), ("Date:", d(q["quote_date"])), ("Valid Until:", d(q["valid_until"])),
                 ("Your Ref.:", q["ref"] if q["ref"] and q["ref"] != q["quote_no"] else "")):
        if not v:
            continue
        doc.set_x(132)
        doc.set_font("Helvetica", "", 9.5)
        doc.cell(26, 5.5, k)
        doc.set_font("Helvetica", "B", 9.5)
        doc.cell(40, 5.5, _l1(v), new_x="LMARGIN", new_y="NEXT")
    doc.set_y(max(y_left, doc.get_y()) + 4)
    doc.set_line_width(0.2)
    doc.set_draw_color(160, 160, 165)
    doc.set_font("Helvetica", "", 7.5)
    with doc.table(col_widths=(7, 19, 31, 34, 15, 9, 18, 16, 17, 20), line_height=4.6, first_row_as_headings=True,
                   text_align=("CENTER",) * 8 + ("RIGHT", "RIGHT"), padding=1.2,
                   headings_style=FontFace(emphasis="BOLD", fill_color=(238, 241, 245))) as t:
        r = t.row()
        for h in PDF_HEADS:
            r.cell(h, align="C")
        for ln in q["lines"]:
            rate, qty = Decimal(str(ln["rate"] or 0)), Decimal(str(ln["qty"]))
            r = t.row()
            for v in (ln["line_no"], ln["sku"], ln["client_part"] or ln["part_number"], ln["description"], ln["hsn"], ln["qty"],
                      ln["make"], stock_text(ln["delivery"]), _money(rate), _money(rate * qty)):
                r.cell(_l1(v))
    sub = Decimal(str(q["subtotal"]))
    disc = sub * Decimal(str(q["disc_pct"])) / 100
    net = sub - disc
    gst = net * GST_DEFAULT / 100 if q["gst_on"] else Decimal(0)
    rows = [("Subtotal (pre-tax)", _money(sub)),
            (f"Discount ({_n(q['disc_pct'])}%)" if q["disc_pct"] else "Discount", _money(disc)),
            ("GST 18%", _money(gst)) if q["gst_on"] else ("GST", "Extra as actual"),
            ("Freight", _money(q["freight"]))]
    doc.ln(4)
    if doc.get_y() > 245:
        doc.add_page()
    doc.set_font("Helvetica", "", 9.5)
    for k, v in rows:
        doc.set_x(128)
        doc.cell(40, 5.5, _l1(k))
        doc.cell(30, 5.5, v, align="R", new_x="LMARGIN", new_y="NEXT")
    doc.set_draw_color(20, 20, 20)
    doc.set_line_width(0.4)
    doc.line(128, doc.get_y() + 0.5, 198, doc.get_y() + 0.5)
    doc.ln(1.5)
    doc.set_x(128)
    doc.set_font("Helvetica", "B", 12)
    doc.cell(40, 7, "Total")
    doc.cell(30, 7, _money(q["total"]), align="R", new_x="LMARGIN", new_y="NEXT")
    doc.ln(5)
    for k, v in (("Payment Terms:", q["pay_terms"]), ("Delivery Terms:", q["price_terms"]), ("Freight Terms:", q["freight_terms"])):
        if not v:
            continue
        doc.set_font("Helvetica", "B", 9.5)
        doc.cell(29, 5.2, k)
        doc.set_font("Helvetica", "", 9.5)
        doc.cell(0, 5.2, _l1(v), new_x="LMARGIN", new_y="NEXT")
    doc.ln(10)
    if doc.get_y() > 270:
        doc.add_page()
    doc.set_font("Helvetica", "", 9.5)
    doc.cell(0, 5, "Regards,", align="R", new_x="LMARGIN", new_y="NEXT")
    doc.set_font("Helvetica", "B", 9.5)
    doc.cell(0, 5, _l1(sign.upper()), align="R", new_x="LMARGIN", new_y="NEXT")
    return bytes(doc.output()), q["quote_no"].replace("/", "-") + ".pdf"
