"""One-time import of the teammate's quotation app export ("Export all demo data (JSON)"), the user's choices of
2026-12-02:
  * prices: CLEAN rows only (SKU in our item list, rate > 0, Active); one rate per party + SKU = the newest row
  * party terms: payment / delivery terms, city, phone, email; only for parties that have none here yet
  * old quotations: read-only history (status 'old', their own numbers, fy 'OLD'); their client part nos. are
    remembered
  * rows without a SKU and the change log: not imported
Additive only: nothing that is already in the platform is changed (ON CONFLICT DO NOTHING). Run again = no
duplicates.

    python scripts/import_quotation_app.py quotation-data.json            # what would be imported (nothing saved)
    python scripts/import_quotation_app.py quotation-data.json --apply    # import
"""
from __future__ import annotations

import json
import re
import sys
import uuid
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.dashboard import party_key  # noqa: E402
from app.db import connect  # noqa: E402

SOURCE = "quotation app import"
NS = uuid.UUID("5d0c4b2e-7a1f-4f3e-9b8a-2c6d0e1f3a55")   # request ids of imported quotations: the same quote = the same id


def num(v) -> Decimal | None:
    try:
        d = Decimal(str(v).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def day(v) -> date | None:
    try:
        return date.fromisoformat(str(v or "")[:10])
    except ValueError:
        return None


def txt(v, n: int) -> str:
    return " ".join(str(v if v is not None else "").split())[:n]


def main(path: str, apply: bool) -> None:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    out = Counter()
    with connect() as conn:
        active = {r["s"] for r in conn.execute("SELECT DISTINCT upper(sku) AS s FROM products WHERE is_active AND coalesce(sku, '') <> ''")}
        # our spelling of a client (Order_Log), when the same client is written a little differently in the file
        ours = {}
        for r in conn.execute("SELECT customer, max(order_date) AS d FROM order_log_lines WHERE customer <> '' GROUP BY customer ORDER BY 2"):
            ours[party_key(r["customer"])] = r["customer"].strip()
        name = lambda p: ours.get(party_key(p), txt(p, 200))  # noqa: E731

        # ---------------- prices: newest clean row per party + SKU
        best: dict[tuple, dict] = {}
        for p in d.get("prices", []):
            sku, rate = txt(p.get("sku"), 60).upper(), num(p.get("rate"))
            if sku not in active or rate is None or rate <= 0 or p.get("status") != "Active" or not party_key(p.get("party")):
                out["prices skipped"] += 1
                continue
            k = (party_key(p["party"]), sku)
            if k not in best or str(p.get("updated") or "") >= str(best[k].get("updated") or ""):
                best[k] = p
        prices = [{"pk": k[0], "party": name(p["party"]), "sku": k[1], "cpart": txt(p.get("cpart"), 80), "rate": num(p["rate"]),
                   "at": day(p.get("updated")) or date.today()} for k, p in best.items()]
        out["price rates (party + SKU)"] = len(prices)
        out["price parties"] = len({x["pk"] for x in prices})

        # ---------------- party terms
        terms = []
        for p, t in (d.get("partyTerms") or {}).items():
            if not party_key(p) or not isinstance(t, dict):
                continue
            terms.append({"pk": party_key(p), "party": name(p), "city": txt(t.get("city"), 80), "pay": txt(t.get("pay"), 120),
                          "price": txt(t.get("del"), 120), "phone": txt(t.get("phone"), 40), "email": txt(t.get("email"), 120)})
        out["party terms"] = len(terms)

        # ---------------- old quotations
        quotes = []
        for q in d.get("quotes", []):
            no = txt(q.get("no"), 80)
            if not no or not party_key(q.get("party")):
                out["quotes skipped"] += 1
                continue
            lines = []
            for i, ln in enumerate(q.get("lines") or [], start=1):
                qty = num(ln.get("qty")) or Decimal(0)
                lines.append({"n": i, "sku": txt(ln.get("sku"), 60).upper(), "part": txt(ln.get("part"), 120), "desc": txt(ln.get("desc"), 300),
                              "make": txt(ln.get("make"), 80), "cpart": txt(ln.get("cpart"), 120), "hsn": txt(ln.get("hsn"), 20),
                              "qty": qty, "rate": num(ln.get("rate")), "stock": num(ln.get("stock"))})
            quotes.append({"no": no, "party": name(q["party"]), "date": day(q.get("date")) or date.today(), "valid": day(q.get("valid")),
                           "status": txt(q.get("status"), 40), "pay": txt(q.get("pay"), 120), "price": txt(q.get("del"), 120),
                           "disc": num(q.get("disc")) or 0, "freight": num(q.get("freight")) or 0, "gst": bool(q.get("gstOn", True)),
                           "phone": txt(q.get("phone"), 40), "email": txt(q.get("email"), 120), "total": num(q.get("total")) or 0,
                           "sub": sum((x["qty"] * (x["rate"] or 0) for x in lines), Decimal(0)), "lines": lines})
        out["old quotations"] = len(quotes)
        out["old quotation lines"] = sum(len(q["lines"]) for q in quotes)
        out["old quotation statuses"] = dict(Counter(q["status"] for q in quotes))
        conn.commit()
        if not apply:
            for k, v in out.items():
                print(f"{k}: {v}")
            print("\nNothing saved. Run again with --apply to import.")
            return

        with conn.transaction():
            n = 0
            for x in prices:
                r = conn.execute("""INSERT INTO price_list (party_key, party, sku, client_part, rate, source, updated_by, updated_at)
                                    VALUES (%s, %s, %s, %s, %s, %s, 'import', %s) ON CONFLICT (party_key, sku) DO NOTHING RETURNING sku""",
                                 (x["pk"], x["party"], x["sku"], x["cpart"], x["rate"], SOURCE,
                                  datetime.combine(x["at"], datetime.min.time()).astimezone())).fetchone()
                if r:
                    n += 1
                    conn.execute("""INSERT INTO price_list_log (username, party_key, party, sku, old_rate, new_rate, source)
                                    VALUES ('import', %s, %s, %s, NULL, %s, %s)""", (x["pk"], x["party"], x["sku"], x["rate"], SOURCE))
            out["saved: price rates"] = n
            n = 0
            for t in terms:
                r = conn.execute("""INSERT INTO quote_party_terms (party_key, party, city, pay_terms, price_terms, freight_terms, phone, email)
                                    VALUES (%s, %s, %s, %s, %s, '', %s, %s) ON CONFLICT (party_key) DO NOTHING RETURNING party_key""",
                                 (t["pk"], t["party"], t["city"], t["pay"], t["price"], t["phone"], t["email"])).fetchone()
                n += bool(r)
            out["saved: party terms"] = n
            n = nl = 0
            seq = conn.execute("SELECT coalesce(max(seq), 0) AS m FROM quotations WHERE fy = 'OLD'").fetchone()["m"]
            for q in quotes:
                if conn.execute("SELECT 1 FROM quotations WHERE quote_no = %s", (q["no"],)).fetchone():
                    continue
                seq += 1
                at = datetime.combine(q["date"], datetime.min.time()).astimezone()
                qid = conn.execute("""INSERT INTO quotations (request_id, quote_no, fy, seq, status, legacy_status, party, quote_date, valid_until,
                                        ref, pay_terms, price_terms, disc_pct, gst_on, freight, subtotal, total, source, created_by,
                                        created_at, updated_by, updated_at, client_phone, client_email)
                                      VALUES (%s, %s, 'OLD', %s, 'old', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'quotation app',
                                        %s, 'import', now(), %s, %s) RETURNING id""",
                                   (uuid.uuid5(NS, q["no"]), q["no"], seq, q["status"], q["party"], q["date"], q["valid"], q["no"],
                                    q["pay"], q["price"], q["disc"], q["gst"], q["freight"], q["sub"], q["total"], SOURCE, at,
                                    q["phone"], q["email"])).fetchone()["id"]
                with conn.cursor() as cur:
                    cur.executemany("""INSERT INTO quotation_lines (quotation_id, line_no, sku, part_number, description, make, client_part,
                                         hsn, qty, rate, stock_then) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                                    [(qid, x["n"], x["sku"], x["part"], x["desc"], x["make"], x["cpart"], x["hsn"], x["qty"], x["rate"], x["stock"])
                                     for x in q["lines"]])
                conn.execute("INSERT INTO quotation_events (quotation_id, username, action, detail) VALUES (%s, 'import', 'imported', %s)",
                             (qid, f"from the quotation app (status there: {q['status']})"))
                pk = party_key(q["party"])
                for x in q["lines"]:   # their part no. for our SKU, as in the app (not when it is just our part no.)
                    if x["sku"] in active and x["cpart"] and re.sub(r"[^0-9A-Z]", "", x["cpart"].upper()) != re.sub(r"[^0-9A-Z]", "", x["part"].upper()):
                        conn.execute("""INSERT INTO quote_client_parts (party_key, sku, client_part) VALUES (%s, %s, %s)
                                        ON CONFLICT (party_key, sku) DO NOTHING""", (pk, x["sku"], x["cpart"]))
                n += 1
                nl += len(q["lines"])
            out["saved: old quotations"] = n
            out["saved: old quotation lines"] = nl
    for k, v in out.items():
        print(f"{k}: {v}")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    main(args[0], "--apply" in sys.argv)
