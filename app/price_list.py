"""Price lists per client (quotations step 4, 2026-12-02).

One rate per client + our SKU, with the client's own part no. Nothing is written by itself: an import is read and
matched first (preview), and only the rows a person keeps are saved with one click; an admin's approval of a
quotation may save its rates (a tick in the approve box). In a quotation the price-list rate is suggested first.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.dashboard import _n, party_key

MAX_ROWS = 2000
MAX_RATE = Decimal(100_000_000)


class PriceListError(ValueError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


# ---------------------------------------------------------------- reading an Excel / CSV price list
def _h(v: Any) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", str(v or "").upper()).strip()


def _col_kind(h: str) -> str | None:
    """What a heading means. The client's own part no. and ours are told apart by the words in the heading;
    "Part Description" / "Item Name" are descriptions, not part numbers."""
    if not h:
        return None
    if re.search(r"\b(TOTAL|AMOUNT|VALUE|GST|TAX)", h):
        return None
    if re.search(r"\b(RATE|PRICE)\b", h):
        return "rate"                       # "Rate after discount" too
    if re.search(r"\bDISC", h):
        return None                         # "Disc %"
    if re.search(r"\bDESC", h) or re.search(r"\b(ITEM|PART|PRODUCT|MATERIAL)\s+NAME\b", h):
        return "description"
    if h in ("SKU", "SKU CODE", "SKU NO", "OUR SKU", "AEE SKU"):
        return "sku"
    if re.search(r"\b(CLIENT|CUSTOMER|BUYER)\b.*\b(PART|CODE|ITEM|MATERIAL)", h):
        return "client_part"
    if re.search(r"\b(OUR|AEE)\b.*\bPART", h):
        return "our_part"
    if re.search(r"\b(PART|ITEM CODE|MATERIAL CODE|MATERIAL NO|ITEM NO|CAT NO|CATALOG)", h):
        return "part"
    if re.search(r"\bDESC", h):
        return "description"
    return None


def _cells(data: bytes, filename: str) -> list[list[Any]]:
    name = (filename or "").lower()
    if name.endswith(".csv") or name.endswith(".txt"):
        text = data.decode("utf-8-sig", errors="replace")
        dialect = "excel-tab" if text.count("\t") > text.count(",") else "excel"
        return [row for row in csv.reader(io.StringIO(text), dialect=dialect)][: MAX_ROWS + 20]
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise PriceListError(f"This file can't be read as Excel (.xlsx) or CSV: {exc}") from None
    try:
        best: list[list[Any]] = []
        for ws in wb.worksheets:   # the tab whose heading has a rate column (the first such tab)
            rows = []
            for n, row in enumerate(ws.iter_rows(values_only=True)):
                if n > MAX_ROWS + 20:
                    break
                rows.append(list(row))
            if _header_at(rows) is not None:
                return rows
            best = best or rows
        return best
    finally:
        wb.close()


def _header_at(rows: list[list[Any]]) -> int | None:
    for i, row in enumerate(rows[:15]):
        kinds = [_col_kind(_h(c)) for c in row]
        if "rate" in kinds and any(k in kinds for k in ("sku", "client_part", "our_part", "part", "description")):
            return i
    return None


def _num(v: Any) -> Decimal | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        d = Decimal(str(v))
    else:
        t = re.sub(r"^(RS\.?|INR|₹)\s*", "", str(v or "").strip(), flags=re.I).replace(",", "").replace("/-", "").strip()
        if not t:
            return None
        try:
            d = Decimal(t)
        except InvalidOperation:
            return None
    return d.quantize(Decimal("0.01")) if d.is_finite() else None


def read_file(data: bytes, filename: str) -> list[dict[str, Any]]:
    """The rows of a price list file: {row, sku, part, client_part, description, rate, rate_text}."""
    rows = _cells(data, filename)
    at = _header_at(rows)
    if at is None:
        raise PriceListError("No heading row found: the file needs a Rate / Price column and a Part No. / SKU / "
                             "Description column (in one of the first 15 rows).")
    heads = [_h(c) for c in rows[at]]
    kinds = [_col_kind(h) for h in heads]
    first = {k: kinds.index(k) for k in set(kinds) if k}
    rates = [i for i, k in enumerate(kinds) if k == "rate"]
    if len(rates) > 1:   # "Old Rate" / "New Rate", "Rate" / "Rate after disc": the new / final one
        pref = [i for i in rates if re.search(r"\b(NEW|REVISED|FINAL|CURRENT|APPROVED|NET|AFTER|DISCOUNTED|OFFER)", heads[i])]
        first["rate"] = pref[0] if pref else rates[0]
    out = []
    for n, row in enumerate(rows[at + 1:], start=at + 2):
        get = lambda k: (str(row[first[k]]).strip() if k in first and first[k] < len(row) and row[first[k]] is not None else "")  # noqa: E731
        r = {"row": n, "sku": get("sku"), "part": get("our_part") or get("part"), "client_part": get("client_part"),
             "description": get("description"), "rate_text": get("rate")}
        if not any(r[k] for k in ("sku", "part", "client_part", "description")):
            continue
        r["rate"] = _num(row[first["rate"]]) if first["rate"] < len(row) else None
        r["rate_col"] = str(rows[at][first["rate"]] or "").strip()
        out.append(r)
        if len(out) > MAX_ROWS:
            raise PriceListError(f"The file has more than {MAX_ROWS} rows: split it.")
    if not out:
        raise PriceListError("The file has a heading but no rows under it.")
    return out


# ---------------------------------------------------------------- matching (preview)
def _option(p: dict) -> dict[str, Any]:
    x = p.get("extra") or {}
    return {"sku": (p.get("sku") or "").upper(), "part_number": p.get("part_number") or "", "description": p.get("description") or "",
            "make": x.get("MAKE") or "", "stock": _n(p.get("stock"))}


def preview(conn, party: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Each row matched to our item list: the SKU column; else the client's part no. remembered from quotations;
    else the part no. searched (one clear match is taken, several or close ones are offered); a description alone
    is offered only. Nothing is saved."""
    from app.quotation import client_part_skus
    from app.search import bulk_search, search_products

    if not party_key(party or ""):
        raise PriceListError("Choose the client first.")
    remembered = client_part_skus(conn, party, [r["client_part"] or r["part"] for r in rows if r["client_part"] or r["part"]])
    queries = []
    for r in rows:
        code = r["sku"] or ""
        cp = r["client_part"] or r["part"]
        if not code and cp and cp in remembered:
            code, r["via"] = remembered[cp]["sku"], "client part no. remembered"
        queries.append(code or r["part"] or r["client_part"])
    found: list = []
    for i in range(0, len(queries), 400):   # bulk_search takes at most MAX_BULK_LINES (500) lines a call
        found += bulk_search(conn, [{"query": q or ""} for q in queries[i:i + 400]])
    have = {x["sku"]: x for x in conn.execute(
        "SELECT sku, rate, valid_until, source, updated_at FROM price_list WHERE party_key = %s", (party_key(party),)).fetchall()}
    conn.commit()
    out = []
    for r, q, f in zip(rows, queries, found or [None] * len(rows)):
        res = (f or {}).get("results") or []
        st = (f or {}).get("status") or "not_found"
        if not q and r["description"]:     # a description alone: offered, never taken by itself
            res, st = search_products(conn, r["description"], limit=5)["results"], "choose"
            conn.commit()
        real = [x for x in res if not x.get("is_sample")]
        pick = real[0] if st == "found" and len(real) == 1 else None
        row = {**{k: r[k] for k in ("row", "sku", "part", "client_part", "description", "rate_text")}, "rate": _n(r["rate"]),
               "via": r.get("via", ""), "status": "found" if pick else ("choose" if res else "not_found"),
               "pick": pick["sku"].upper() if pick and pick.get("sku") else None,
               "options": [] if pick else [_option(x) for x in res if x.get("sku")][:6]}
        if row["rate"] is None or row["rate"] <= 0:
            row["problem"] = "no rate" if not r["rate_text"] else f"rate \"{r['rate_text']}\" is not a number"
        old = have.get(row["pick"]) if row["pick"] else None
        row["now"] = {"rate": _n(old["rate"]), "valid_until": old["valid_until"].isoformat() if old["valid_until"] else None} if old else None
        out.append(row)
    return {"party": party, "rows": out, "rate_column": rows[0].get("rate_col", "") if rows else "",
            "summary": {s: sum(1 for x in out if x["status"] == s) for s in ("found", "choose", "not_found")}}


# ---------------------------------------------------------------- saving / reading
def _who(user: dict[str, Any] | None) -> str:
    return str((user or {}).get("username") or "")[:60]


def save(conn, party: str, rows: list[dict[str, Any]], user: dict[str, Any] | None, source: str,
         valid_until: str | date | None = None) -> dict[str, Any]:
    """Save these rates for the client (one per SKU; the same SKU twice = the last row). Every change is logged."""
    pk = party_key(party or "")
    party = " ".join(str(party or "").split())[:200]
    if not pk:
        raise PriceListError("Choose the client first.")
    until = None
    if valid_until:
        try:
            until = valid_until if isinstance(valid_until, date) else date.fromisoformat(str(valid_until)[:10])
        except ValueError:
            raise PriceListError("Valid until is not a date.") from None
    clean: dict[str, dict] = {}
    problems = []
    for i, r in enumerate(rows, start=1):
        sku = str(r.get("sku") or "").strip().upper()
        rate = _num(r.get("rate"))
        if not sku:
            problems.append(f"row {i}: no SKU")
        elif rate is None or rate <= 0 or rate > MAX_RATE:
            problems.append(f"row {i} ({sku}): the rate is not right")
        else:
            clean[sku] = {"sku": sku, "rate": rate, "client_part": " ".join(str(r.get("client_part") or "").split())[:80]}
    if clean:
        known = {x["sku"] for x in conn.execute("SELECT DISTINCT upper(sku) AS sku FROM products WHERE upper(sku) = ANY(%s)",
                                                 (list(clean),)).fetchall()}
        conn.commit()
        for sku in [s for s in clean if s not in known]:
            problems.append(f"{sku} is not in the item list")
            del clean[sku]
    if problems:
        raise PriceListError("Nothing was saved. Fix: " + "; ".join(problems[:20]) + (" …" if len(problems) > 20 else ""))
    if not clean:
        raise PriceListError("No rows to save.")
    uname, source = _who(user), " ".join(str(source or "").split())[:120]
    changed = same = 0
    with conn.transaction():
        old = {x["sku"]: x for x in conn.execute("SELECT sku, rate, client_part FROM price_list WHERE party_key = %s AND sku = ANY(%s) FOR UPDATE",
                                                  (pk, list(clean))).fetchall()}
        for sku, r in clean.items():
            o = old.get(sku)
            cpart = r["client_part"] or (o["client_part"] if o else "")
            conn.execute("""INSERT INTO price_list (party_key, party, sku, client_part, rate, valid_until, source, updated_by)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (party_key, sku) DO UPDATE SET party = EXCLUDED.party, client_part = EXCLUDED.client_part,
                              rate = EXCLUDED.rate, valid_until = EXCLUDED.valid_until, source = EXCLUDED.source,
                              updated_by = EXCLUDED.updated_by, updated_at = now()""",
                         (pk, party, sku, cpart, r["rate"], until, source, uname))
            if o and o["rate"] == r["rate"]:
                same += 1
                continue
            changed += 1
            conn.execute("""INSERT INTO price_list_log (username, party_key, party, sku, old_rate, new_rate, source)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)""", (uname, pk, party, sku, o["rate"] if o else None, r["rate"], source))
    return {"status": "ok", "saved": len(clean), "changed": changed, "same": same, "party": party}


def remove(conn, party: str, sku: str, user: dict[str, Any] | None) -> dict[str, Any]:
    pk, sku = party_key(party or ""), str(sku or "").strip().upper()
    with conn.transaction():
        o = conn.execute("DELETE FROM price_list WHERE party_key = %s AND sku = %s RETURNING party, rate", (pk, sku)).fetchone()
        if not o:
            raise PriceListError(f"{sku} is not in this client's price list.", 404)
        conn.execute("""INSERT INTO price_list_log (username, party_key, party, sku, old_rate, new_rate, source)
                        VALUES (%s, %s, %s, %s, %s, NULL, 'removed')""", (_who(user), pk, o["party"], sku, o["rate"]))
    return {"status": "ok"}


def listing(conn, party: str = "", q: str = "", limit: int = 2000) -> dict[str, Any]:
    """The clients that have a price list, and (party given) its rows with our item's part no. / description."""
    clients = conn.execute("""SELECT party_key, max(party) AS party, count(*) AS items, max(updated_at) AS updated_at
                              FROM price_list GROUP BY party_key ORDER BY max(party)""").fetchall()
    rows = []
    pk = party_key(party or "")
    if pk:
        like = f"%{q.strip()}%" if q.strip() else "%"
        rows = conn.execute("""SELECT l.*, p.part_number, p.description, p.extra->>'MAKE' AS make, s.closing_stock AS stock
                               FROM price_list l LEFT JOIN LATERAL (SELECT part_number, description, extra FROM products
                                 WHERE upper(sku) = l.sku ORDER BY is_active DESC, id DESC LIMIT 1) p ON true
                               LEFT JOIN product_stock s ON s.sku = l.sku
                               WHERE l.party_key = %s AND (l.sku ILIKE %s OR l.client_part ILIKE %s OR p.part_number ILIKE %s
                                 OR p.description ILIKE %s) ORDER BY l.sku LIMIT %s""", (pk, like, like, like, like, limit)).fetchall()
    log = conn.execute("""SELECT at, username, sku, old_rate, new_rate, source FROM price_list_log WHERE party_key = %s
                          ORDER BY id DESC LIMIT 50""", (pk,)).fetchall() if pk else []
    conn.commit()
    today = date.today()
    return {"clients": [{"party": c["party"], "items": c["items"], "updated_at": c["updated_at"].astimezone().isoformat()} for c in clients],
            "rows": [{"sku": r["sku"], "client_part": r["client_part"], "rate": _n(r["rate"]), "part_number": r["part_number"] or "",
                      "description": r["description"] or "", "make": r["make"] or "", "stock": _n(r["stock"]),
                      "valid_until": r["valid_until"].isoformat() if r["valid_until"] else None,
                      "expired": r["valid_until"] is not None and r["valid_until"] < today, "source": r["source"],
                      "updated_by": r["updated_by"], "updated_at": r["updated_at"].astimezone().isoformat()} for r in rows],
            "log": [{"at": x["at"].astimezone().isoformat(), "username": x["username"], "sku": x["sku"], "old_rate": _n(x["old_rate"]),
                     "new_rate": _n(x["new_rate"]), "source": x["source"]} for x in log]}


def for_party(conn, party: str, skus: list[str]) -> dict[str, dict[str, Any]]:
    """This client's price-list rate for these SKUs, still valid today."""
    pk = party_key(party or "")
    if not pk or not skus:
        return {}
    rows = conn.execute("""SELECT sku, rate, valid_until, source, updated_at FROM price_list WHERE party_key = %s AND sku = ANY(%s)
                           AND (valid_until IS NULL OR valid_until >= (now() AT TIME ZONE 'Asia/Kolkata')::date)""",
                        (pk, [s.upper() for s in skus])).fetchall()
    conn.commit()
    return {r["sku"]: {"rate": _n(r["rate"]), "valid_until": r["valid_until"].isoformat() if r["valid_until"] else None,
                       "source": r["source"], "date": r["updated_at"].date().isoformat()} for r in rows}
