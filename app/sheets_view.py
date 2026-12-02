"""The Sheets page (2026-12-02, the user's choice: view-only + a Changes tab).

The platform's own copies of the Google Sheets (read every few minutes), shown as tables: search all columns,
filter each column, sort, page, and export to Excel. Nothing here writes to the sheets.
"""
from __future__ import annotations

import io
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.dashboard import _n

_DATE = "coalesce(to_char(move_date, 'DD/MM/YYYY'), date_text)"
# column: (key, label, SQL shown, SQL sorted by, kind)   kind: text | num | date
_MOVE_BASE = [("sheet_row", "Row", "sheet_row", "sheet_row", "num"), ("date", "Date", _DATE, "move_date", "date")]
TABS: dict[str, dict[str, Any]] = {
    "orderlog": {"name": "Order_Log", "src": "Order_Log", "from": "order_log_lines", "where": "true", "sort": "sheet_row", "group": "order_number",
                 "cols": [("sheet_row", "Row", "sheet_row", "sheet_row", "num"),
                          ("date", "Date", "to_char(order_date, 'DD/MM/YYYY')", "order_date", "date"),
                          ("order_number", "Order No", "order_number", "order_number", "text"), ("customer", "Client", "customer", "customer", "text"),
                          ("po_number", "PO No", "po_number", "po_number", "text"), ("enquiry_number", "Enquiry", "enquiry_number", "enquiry_number", "text"),
                          ("sku", "SKU", "sku", "sku", "text"), ("part_number", "Part No", "part_number", "part_number", "text"),
                          ("description", "Description", "description", "description", "text"), ("make", "Make", "make", "make", "text"),
                          ("qty", "Qty", "ordered_qty", "ordered_qty", "num"), ("rate", "Rate", "unit_price", "unit_price", "num"),
                          ("status", "Status", "status", "status", "text")]},
    "pick": {"name": "Picklist (Out)", "src": "In/Out (Manual)1 · Out rows", "from": "stock_moves",
             "where": "source = 'manual' AND direction = 'Out'", "sort": "sheet_row", "group": "ref",
             "cols": _MOVE_BASE + [("ref", "P.O. / Order (J)", "ref", "ref", "text"), ("party", "Client (K)", "party", "party", "text"),
                                   ("invoice_no", "Invoice (L)", "invoice_no", "invoice_no", "text"), ("sku", "SKU", "sku", "sku", "text"),
                                   ("part_number", "Part No", "part_number", "part_number", "text"), ("description", "Description", "description", "description", "text"),
                                   ("make", "Make", "make", "make", "text"), ("qty", "Qty", "qty", "qty", "num"), ("price", "Price (N)", "unit_price", "unit_price", "num"),
                                   ("location", "Location", "location", "location", "text")]},
    "lp": {"name": "Local Purchase (In)", "src": "In/Out (Manual)1 · In rows", "from": "stock_moves",
           "where": "source = 'manual' AND direction = 'In'", "sort": "sheet_row", "group": "invoice_no",
           "cols": _MOVE_BASE + [("party", "Supplier (K)", "party", "party", "text"), ("invoice_no", "Invoice (L)", "invoice_no", "invoice_no", "text"),
                                 ("ref", "Ref (J)", "ref", "ref", "text"), ("sku", "SKU", "sku", "sku", "text"),
                                 ("part_number", "Part No", "part_number", "part_number", "text"), ("description", "Description", "description", "description", "text"),
                                 ("make", "Make", "make", "make", "text"), ("qty", "Qty", "qty", "qty", "num"), ("price", "Price (N)", "unit_price", "unit_price", "num"),
                                 ("value", "Value", "round(qty * unit_price, 2)", "qty * unit_price", "num")]},
    "import": {"name": "IMPORT IN", "src": "IMPORT IN", "from": "stock_moves", "where": "source = 'import'", "sort": "sheet_row", "group": "ref",
               "cols": _MOVE_BASE + [("party", "Supplier", "party", "party", "text"), ("ref", "Invoice", "ref", "ref", "text"),
                                     ("sku", "SKU", "sku", "sku", "text"), ("part_number", "Part No", "part_number", "part_number", "text"),
                                     ("description", "Description", "description", "description", "text"), ("make", "Make", "make", "make", "text"),
                                     ("qty", "Qty", "qty", "qty", "num"), ("price", "Rate INR", "unit_price", "unit_price", "num"),
                                     ("location", "Location", "location", "location", "text")]},
    "stock": {"name": "Stock (IMS)", "src": "IMS · closing stock + the item list",
              "from": """product_stock s LEFT JOIN LATERAL (SELECT part_number, description, extra FROM products p
                         WHERE upper(p.sku) = s.sku ORDER BY is_active DESC, id DESC LIMIT 1) p ON true""",
              "where": "true", "sort": "s.sku", "dir": "asc", "group": None,
              "cols": [("sku", "SKU", "s.sku", "s.sku", "text"), ("part_number", "Part No", "p.part_number", "p.part_number", "text"),
                       ("description", "Description", "p.description", "p.description", "text"),
                       ("make", "Make", "p.extra->>'MAKE'", "p.extra->>'MAKE'", "text"), ("location", "Location", "p.extra->>'LOCATION'", "p.extra->>'LOCATION'", "text"),
                       ("stock", "Closing stock", "s.closing_stock", "s.closing_stock", "num")]},
    "changes": {"name": "Changes", "src": "what changed in the sheets between two reads", "from": "sheet_changes", "where": "true",
                "sort": "id", "group": None,
                "cols": [("at", "When", "at", "at", "date"),   # shown in the PC's time (not the database's UTC)
                         ("tab", "Sheet", "tab", "tab", "text"), ("kind", "What", "kind", "kind", "text"), ("sheet_row", "Row", "sheet_row", "sheet_row", "num"),
                         ("ref", "Order / party", "ref", "ref", "text"), ("sku", "SKU", "sku", "sku", "text"),
                         ("summary", "Details", "summary", "summary", "text"), ("via", "From", "via", "via", "text")]},
}
MAX_PAGE = 1000
MAX_EXPORT = 60000


class SheetsError(ValueError):
    pass


def _query(tab: str, q: str, filters: dict[str, str], sort: str, direction: str, kinds: list[str] | None = None):
    t = TABS.get(tab)
    if not t:
        raise SheetsError("No such tab.")
    cols = {c[0]: c for c in t["cols"]}
    where, args = [t["where"]], []
    if q.strip():
        where.append("(" + " OR ".join(f"coalesce(({c[2]})::text, '') ILIKE %s" for c in t["cols"]) + ")")
        args += [f"%{q.strip()}%"] * len(t["cols"])
    for k, v in filters.items():
        if k in cols and v.strip():
            where.append(f"coalesce(({cols[k][2]})::text, '') ILIKE %s")
            args.append(f"%{v.strip()}%")
    if tab == "changes" and kinds:
        where.append("kind = ANY(%s)")
        args.append(kinds)
    order = cols[sort][3] if sort in cols else t["sort"]
    d = "ASC" if (direction or t.get("dir", "desc")).lower() == "asc" else "DESC"
    return t, f"FROM {t['from']} WHERE {' AND '.join(where)}", args, f"{order} {d} NULLS LAST"


def rows(conn, tab: str, q: str = "", filters: dict[str, str] | None = None, sort: str = "", direction: str = "",
         limit: int = 300, offset: int = 0, kinds: list[str] | None = None) -> dict[str, Any]:
    t, frm, args, order = _query(tab, q, filters or {}, sort, direction, kinds)
    total = conn.execute(f"SELECT count(*) AS n {frm}", args).fetchone()["n"]
    sel = ", ".join(f"({c[2]}) AS {c[0]}" for c in t["cols"]) + (f", {t['group']} AS _grp" if t.get("group") else "")
    data = conn.execute(f"SELECT {sel} {frm} ORDER BY {order} LIMIT %s OFFSET %s",
                        args + [max(1, min(limit, MAX_PAGE)), max(0, offset)]).fetchall()
    synced = conn.execute("SELECT name, last_ok_at FROM sync_status WHERE name IN ('moves', 'orderlog', 'stock')").fetchall()
    conn.commit()
    out = []
    for r in data:
        out.append({k: (_n(v) if isinstance(v, Decimal) else v.astimezone().isoformat() if isinstance(v, datetime) else v)
                    for k, v in r.items()})
    return {"tab": tab, "name": t["name"], "src": t["src"], "cols": [{"key": c[0], "label": c[1], "kind": c[4]} for c in t["cols"]],
            "rows": out, "total": total, "offset": offset,
            "synced": {s["name"]: s["last_ok_at"].astimezone().isoformat() if s["last_ok_at"] else None for s in synced}}


def counts(conn) -> dict[str, int]:
    out = {}
    for k, t in TABS.items():
        out[k] = conn.execute(f"SELECT count(*) AS n FROM {t['from']} WHERE {t['where']}").fetchone()["n"]
    out["changes_recent"] = conn.execute("""SELECT count(*) AS n FROM sheet_changes WHERE kind IN ('changed', 'removed')
                                            AND via = '' AND at > now() - interval '1 day'""").fetchone()["n"]
    conn.commit()
    return out


def export_xlsx(conn, tab: str, q: str = "", filters: dict[str, str] | None = None, sort: str = "", direction: str = "",
                kinds: list[str] | None = None) -> tuple[bytes, str]:
    import openpyxl
    from openpyxl.styles import Font
    t, frm, args, order = _query(tab, q, filters or {}, sort, direction, kinds)
    sel = ", ".join(f"({c[2]}) AS {c[0]}" for c in t["cols"])
    data = conn.execute(f"SELECT {sel} {frm} ORDER BY {order} LIMIT %s", args + [MAX_EXPORT]).fetchall()
    conn.commit()
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(t["name"][:31].replace("/", "-"))
    head = []
    for c in t["cols"]:
        cell = openpyxl.cell.WriteOnlyCell(ws, value=c[1])
        cell.font = Font(bold=True)
        head.append(cell)
    ws.append(head)
    for r in data:
        ws.append([float(v) if isinstance(v, Decimal) else v.astimezone().strftime("%d/%m/%Y %H:%M") if isinstance(v, datetime)
                   else v.isoformat() if isinstance(v, date) else v for v in r.values()])
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue(), f"{t['name'].replace('/', '-').replace(' ', '_')}-{date.today().isoformat()}.xlsx"
