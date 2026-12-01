"""Quotation (SAMPLE, 2026-12-01): rate suggestions for the lines of a quotation. Read-only: nothing is saved yet.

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
