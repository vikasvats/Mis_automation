"""Edit history, told as actions (the user's request 2026-12-04): one card per Save instead of one line per cell.

Each card says WHO (full name, login, role, the computer's IP from the activity log), WHAT in plain words
("changed order AEE/ORD/748: item AE1873 Qty 5 → 10", "made a new BOM AE5553 = 10 × AE5555 + 5 × AE1111"), WHERE in
the sheet, and the RESULT (saved / not saved and why / undone by whom and when). The cells stay available under it.
Read-only: built from sheet_edits (+ users, activity_log, bom_changes, order_log_lines, products).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

KINDS = {   # filter -> which cells
    "order": ("(e.tab = 'Order_Log' OR (e.field = 'deleted' AND e.note NOT LIKE 'Purchase%%' "
              "AND e.note NOT LIKE 'Dispatch%%'))"),
    "invoice": "e.tab = 'In/Out (Manual)1' AND e.field = 'supplier_invoice'",
    "price": "e.tab = 'In/Out (Manual)1' AND e.field = 'purchase_price'",
    "purchase": ("e.tab = 'In/Out (Manual)1' AND (e.field IN ('purchase_party', 'purchase_date', 'purchase_sku', "
                 "'purchase_qty') OR e.note LIKE 'Purchase%%')"),
    "dispatch": "e.tab = 'In/Out (Manual)1' AND (e.field IN ('out_client', 'out_po', 'out_invoice', "
                 "'out_date', 'out_sku', 'out_qty', 'out_price') OR e.note LIKE 'Dispatch%%')",
    "bom": "e.tab LIKE 'BOM %%'",
}
ORDER_FIELDS = [("sku", "SKU"), ("part_number", "Part no."), ("description", "Description"), ("make", "Make"),
                ("quoted_qty", "Quoted qty"), ("qty", "Qty"), ("unit_price", "Price")]
BOM_COLS = {("BOM Raw", "A"): "Used In FG", ("BOM Raw", "C"): "Item Name", ("BOM Raw", "F"): "Quantity",
            ("BOM FG", "B"): "SKU", ("BOM Raw Material", "B"): "SKU", ("BOM Raw Material", "D"): "Unit"}


def _money(v: str) -> str:
    if v in ("", None):
        return "blank"
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        return str(v)
    return "₹" + (f"{d:,.0f}" if d == d.to_integral() else f"{d:,.2f}")


def _v(v: str) -> str:
    return "blank" if v in ("", None) else str(v)


def _ranges(rows: list[int]) -> str:
    """[5, 6, 7, 10] -> "5–7, 10" """
    out: list[list[int]] = []
    for r in sorted(set(r for r in rows if r)):
        if out and r == out[-1][1] + 1:
            out[-1][1] = r
        else:
            out.append([r, r])
    return ", ".join(f"{a}–{b}" if b != a else str(a) for a, b in out)


def _cell(r: dict[str, Any]) -> dict[str, Any]:
    from app.sheet_edit import LABELS
    label = BOM_COLS.get((r["tab"], r["col"])) or LABELS.get(r["field"], r["field"])
    return {"id": r["id"], "at": r["at"].astimezone().isoformat(), "username": r["username"], "full_name": r.get("full_name") or "",
            "request_id": str(r["request_id"]), "tab": r["tab"], "row": r["sheet_row"], "col": r["col"], "field": r["field"],
            "label": label, "ref": r["ref"], "sku": r["sku"], "old": r["old_value"], "new": r["new_value"], "status": r["status"],
            "reason": r["reason"], "undo_of": r["undo_of"], "undone_by": r["undone_by"], "note": r.get("note") or "",
            "can_undo": r["status"] == "written" and r["undone_by"] is None and r["undo_of"] is None
                        and (r["col"] != "" or (r["field"] == "added" and (r["sheet_row"] or 0) > 0))}


# ---------------------------------------------------------------- what happened, in words
def _order_story(cells: list[dict], names: dict[int, str]) -> tuple[str, list[str], str]:
    ref = cells[0]["ref"]
    lines, rows, order_level = [], [], []
    seen_order: set = set()
    by_row: dict[int, list[dict]] = defaultdict(list)
    for c in cells:
        by_row[c["sheet_row"]].append(c)
    adds = by_row.pop(0, [])
    cancelled = 0
    for row, cs in sorted(by_row.items()):
        rows.append(row)
        f = {c["field"]: c for c in cs}
        for k in ("customer", "po_number"):       # the order's client / PO: written on every row, told once
            if k in f and (k, f[k]["old_value"], f[k]["new_value"]) not in seen_order:
                seen_order.add((k, f[k]["old_value"], f[k]["new_value"]))
                order_level.append(f"{'Client' if k == 'customer' else 'PO no.'}: {_v(f[k]['old_value'])} → {_v(f[k]['new_value'])}")
        sku = f["sku"]["new_value"] if "sku" in f else cs[0]["sku"]
        item = f"{sku}" + (f" ({names[row]})" if names.get(row) else "")
        if "deleted" in f:     # the row is gone: what it was is in old_value
            lines.append(f"Deleted row {row}: {f['deleted']['old_value']}")
            continue
        parts = []
        if "status" in f:
            new, old = f["status"]["new_value"] or "", f["status"]["old_value"] or ""
            if new.upper().startswith("CANCELLED"):
                why = " · ".join(new.split(" · ")[1:])
                parts.append("cancelled this item" + (f" ({why})" if why else ""))
            elif old.upper().startswith("CANCELLED"):
                parts.append("brought this item back (not cancelled)")
            else:
                parts.append(f"Status {_v(old)} → {_v(new)}")
        for k, label in ORDER_FIELDS:
            if k in f:
                o, n = f[k]["old_value"], f[k]["new_value"]
                parts.append(f"{label} {_money(o)} → {_money(n)}" if k == "unit_price" else f"{label} {_v(o)} → {_v(n)}")
        if parts:
            cancelled += parts == ["cancelled this item"]      # only cancelled, nothing else changed
            lines.append(f"Item {item}: " + " · ".join(parts))
    for a in adds:
        lines.append(f"Added item {a['new_value']}")
    title = ("added items to order" if adds and not by_row else "cancelled items in order" if cancelled and cancelled == len(lines)
             else "changed order") + f" {ref}"
    notes = {c.get("note") or "" for c in cells}
    if all(c["field"] == "deleted" for c in cells):
        title = (f"deleted the whole order {ref}" if any(n.startswith("Whole order deleted") for n in notes)
                 else f"deleted item{'s' if len(cells) > 1 else ''} of order {ref}")
    elif any(n.startswith("Whole order cancelled") for n in notes):
        title = f"cancelled the whole order {ref}"
    elif all(c["field"] == "status" and "added by mistake" in (c["new_value"] or "") for c in cells):
        title = f"took back the item{'s' if len(cells) > 1 else ''} added to order {ref} by mistake"
        lines = [f"Item {c['sku']}" + (f" ({names[c['sheet_row']]})" if names.get(c["sheet_row"]) else "") + ": cancelled"
                 for c in cells]
    where = "Order_Log " + (f"row{'s' if len(set(rows)) > 1 else ''} {_ranges(rows)}" if rows else "new rows")
    return title, order_level + lines, where


PURCHASE_FIELDS = {"purchase_party", "purchase_date", "purchase_sku", "purchase_qty"}


def _is_purchase_change(cells: list[dict]) -> bool:
    """Edit / Delete purchase (app/purchase_edit.py): its cells carry a "Purchase ..." note."""
    return any(c["field"] in PURCHASE_FIELDS or (c.get("note") or "").startswith("Purchase") for c in cells)


def _purchase_story(cells: list[dict]) -> tuple[str, list[str], str]:
    party = cells[0]["ref"]
    rows = [c["sheet_row"] for c in cells]
    where = f"In/Out (Manual)1 row{'s' if len(set(rows)) > 1 else ''} {_ranges(rows)}"
    if all(c["field"] == "deleted" for c in cells):
        whole = any((c.get("note") or "").startswith("Purchase deleted") for c in cells)
        title = f"deleted {'the purchase' if whole else 'items of the purchase'} from {party}"
        return title, [f"Deleted row {c['sheet_row']}: {c['old_value']}" for c in cells], where
    head, seen, lines = [], set(), []
    by_row: dict[int, list[dict]] = defaultdict(list)
    for c in cells:
        by_row[c["sheet_row"]].append(c)
    for row, cs in sorted(by_row.items()):
        parts = []
        for c in cs:
            o, n = c["old_value"], c["new_value"]
            if c["field"] in ("purchase_party", "supplier_invoice", "purchase_date"):   # the whole purchase: told once
                label = {"purchase_party": "Party", "supplier_invoice": "Invoice no.", "purchase_date": "Date"}[c["field"]]
                if (label, o, n) not in seen:
                    seen.add((label, o, n))
                    head.append(f"{label}: {_v(o)} → {_v(n)}")
            elif c["field"] == "purchase_price":
                parts.append(f"Price {_money(o)} → {_money(n)}")
            else:
                parts.append(f"{'SKU' if c['field'] == 'purchase_sku' else 'Qty'} {_v(o)} → {_v(n)}")
        if parts:
            lines.append(f"{cs[0]['sku']} (row {row}): " + " · ".join(parts))
    return f"changed the purchase from {party}", head + lines, where


def _is_dispatch_change(cells: list[dict]) -> bool:
    """Edit / Delete dispatch (app/dispatch_edit.py): out_* fields, or a "Dispatch ..." note."""
    return any(c["field"].startswith("out_") or (c.get("note") or "").startswith("Dispatch") for c in cells)


DISPATCH_HEAD = {"out_client": "Client", "out_po": "PO", "out_invoice": "Our invoice no.", "out_date": "Date"}


def _dispatch_story(cells: list[dict]) -> tuple[str, list[str], str]:
    client = cells[0]["ref"]
    rows = [c["sheet_row"] for c in cells]
    where = f"In/Out (Manual)1 row{'s' if len(set(rows)) > 1 else ''} {_ranges(rows)}"
    if all(c["field"] == "deleted" for c in cells):
        whole = any((c.get("note") or "").startswith("Dispatch deleted") for c in cells)
        title = f"deleted {'the dispatch' if whole else 'items of the dispatch'} to {client}"
        return title, [f"Deleted row {c['sheet_row']}: {c['old_value']}" for c in cells], where
    head, seen, lines = [], set(), []
    by_row: dict[int, list[dict]] = defaultdict(list)
    for c in cells:
        by_row[c["sheet_row"]].append(c)
    for row, cs in sorted(by_row.items()):
        parts = []
        for c in cs:
            o, n = c["old_value"], c["new_value"]
            if c["field"] in DISPATCH_HEAD:          # the whole dispatch: told once
                label = DISPATCH_HEAD[c["field"]]
                if (label, o, n) not in seen:
                    seen.add((label, o, n))
                    head.append(f"{label}: {_v(o)} → {_v(n)}")
            elif c["field"] == "out_price":
                parts.append(f"Price {_money(o)} → {_money(n)}")
            else:
                parts.append(f"{'SKU' if c['field'] == 'out_sku' else 'Qty'} {_v(o)} → {_v(n)}")
        if parts:
            lines.append(f"{cs[0]['sku']} (row {row}): " + " · ".join(parts))
    return f"changed the dispatch to {client}", head + lines, where


def _inout_story(cells: list[dict], field: str) -> tuple[str, list[str], str]:
    party = cells[0]["ref"]
    rows = [c["sheet_row"] for c in cells]
    if field == "deleted":    # the Out rows of deleted order items (ref = the order number)
        title = f"deleted the Out rows of order {party}"
        lines = [f"Deleted row {c['sheet_row']}: {c['old_value']}" for c in cells]
    elif field == "supplier_invoice":
        title = f"typed the invoice no. of a purchase from {party}"
        lines = [f"{c['sku']} (row {c['sheet_row']}): invoice no. {_v(c['old_value'])} → {_v(c['new_value'])}" for c in cells]
    else:
        title = f"set the purchase price of items bought from {party}"
        lines = [f"{c['sku']} (row {c['sheet_row']}): {_money(c['old_value'])} → {_money(c['new_value'])}" for c in cells]
    return title, lines, f"In/Out (Manual)1 row{'s' if len(rows) > 1 else ''} {_ranges(rows)}"


def _bom_story(conn, cells: list[dict], change: dict | None, undo: bool) -> tuple[str, list[str], str]:
    psku = cells[0]["ref"]
    tabs: dict[str, list[int]] = defaultdict(list)
    for c in cells:
        tabs[c["tab"]].append(c["sheet_row"])
    where = "BOM sheet: " + " · ".join(f"{t[4:]} row{'s' if len(set(r)) > 1 else ''} {_ranges(r)}"
                                       for t, r in sorted(tabs.items(), key=lambda x: ["BOM Raw", "BOM FG", "BOM Raw Material"].index(x[0])
                                                          if x[0] in ("BOM Raw", "BOM FG", "BOM Raw Material") else 9))
    lines = []
    kind = "new"
    if change:
        kind = change["kind"]
        skus = [psku] + [x["sku"] for x in change["lines"]]
        pn = {r["sku"]: r["part_number"] for r in conn.execute(
            "SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number FROM products WHERE upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC",
            (skus,)).fetchall()}
        kids = " + ".join(f"{_qty(x['qty'])} × {x['sku']}" + (f" ({pn[x['sku']]})" if pn.get(x["sku"]) else "") for x in change["lines"])
        lines.append(f"{psku}" + (f" ({pn[psku]})" if pn.get(psku) else "") + f" = {kids}")
        if change.get("note"):
            lines.append(f"Note: {change['note']}")
    cleared = sorted({c["sheet_row"] for c in cells if c["tab"] == "BOM Raw" and c["new_value"] == "" and c["old_value"] != ""})
    if cleared and not undo:
        lines.append(f"Old rows of this BOM cleared in the Raw tab: {_ranges(cleared)}")
    what = "a new BOM" if kind == "new" else "the BOM"
    title = (f"took back {what} {psku} from the BOM sheet" if undo else
             f"{'made a new BOM' if kind == 'new' else 'changed the BOM'} {psku} in the BOM sheet")
    return title, lines, where


def _qty(q: Any) -> str:
    try:
        d = Decimal(str(q))
        return str(d.to_integral()) if d == d.to_integral() else str(d.normalize())
    except InvalidOperation:
        return str(q)


def _story(conn, cells: list[dict], ctx: dict) -> dict[str, Any]:
    tab = cells[0]["tab"]
    undo = any(c["undo_of"] for c in cells)
    if tab == "Order_Log":
        kind = "order"
        title, lines, where = _order_story(cells, ctx["names"])
    elif tab.startswith("BOM "):
        kind = "bom"
        title, lines, where = _bom_story(conn, cells, ctx["changes"].get(ctx["orig_of"].get(str(cells[0]["request_id"]), str(cells[0]["request_id"]))), undo)
    elif _is_dispatch_change(cells):
        kind = "dispatch"
        title, lines, where = _dispatch_story(cells)
    elif _is_purchase_change(cells):
        kind = "purchase"
        title, lines, where = _purchase_story(cells)
    else:
        kind = {"supplier_invoice": "invoice", "deleted": "order"}.get(cells[0]["field"], "price")
        title, lines, where = _inout_story(cells, cells[0]["field"])
    if undo and kind != "bom" and not title.startswith("took back"):
        title = "undid: " + title
    return {"kind": kind, "title": title, "lines": lines, "where": where, "undo": undo}


# ---------------------------------------------------------------- the list
def actions(conn, q: str = "", kind: str = "", who: str = "", days: int | None = None, ref: str = "",
            limit: int = 150) -> dict[str, Any]:
    where, args = ["true"], []
    if kind in KINDS:
        where.append(KINDS[kind])
    if who:
        where.append("e.username = %s")
        args.append(who)
    if days:
        where.append("e.at > now() - make_interval(days => %s)")
        args.append(int(days))
    if ref:
        where.append("upper(e.ref) = upper(%s)")
        args.append(ref)
    for w in (q or "").split()[:5]:
        where.append("(e.ref ILIKE %s OR e.sku ILIKE %s OR e.username ILIKE %s OR u.full_name ILIKE %s OR e.old_value ILIKE %s "
                     "OR e.new_value ILIKE %s)")
        args += [f"%{w}%"] * 6
    rids = [r["request_id"] for r in conn.execute(
        f"""SELECT e.request_id, max(e.id) AS m FROM sheet_edits e LEFT JOIN users u ON u.username = e.username
            WHERE {' AND '.join(where)} GROUP BY e.request_id ORDER BY m DESC LIMIT %s""",
        (*args, max(1, min(limit, 500)))).fetchall()]
    if not rids:
        conn.commit()
        return {"actions": [], "people": _people(conn)}
    rows = conn.execute("""SELECT e.*, u.full_name, u.role FROM sheet_edits e LEFT JOIN users u ON u.username = e.username
                           WHERE e.request_id = ANY(%s) ORDER BY e.id""", (rids,)).fetchall()
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[str(r["request_id"])].append(r)
    # undos: which Save each one undid, and who undid a Save (and when)
    undo_ids = sorted({r["undo_of"] for r in rows if r["undo_of"]})
    undone_ids = sorted({r["undone_by"] for r in rows if r["undone_by"]})
    orig_of = {}
    if undo_ids:
        m = {r["id"]: str(r["request_id"]) for r in conn.execute("SELECT id, request_id FROM sheet_edits WHERE id = ANY(%s)", (undo_ids,)).fetchall()}
        for r in rows:
            if r["undo_of"]:
                orig_of[str(r["request_id"])] = m.get(r["undo_of"], "")
    undoer = {}
    if undone_ids:
        for r in conn.execute("""SELECT e.id, e.request_id, e.username, e.at, e.field, u.full_name FROM sheet_edits e
                                 LEFT JOIN users u ON u.username = e.username WHERE e.id = ANY(%s)""", (undone_ids,)).fetchall():
            if r["field"] != "deleted":   # its row was deleted later (Delete item): no Undo, but not "undone" either
                undoer[r["id"]] = r
    # BOM writes: the saved BOM behind them
    bom_rids = {rid for rid, cs in groups.items() if cs[0]["tab"].startswith("BOM ")}
    want = list(bom_rids | {orig_of[r] for r in bom_rids if orig_of.get(r)})
    changes = {str(r["apply_request"]): r for r in conn.execute(
        "SELECT apply_request, kind, lines, note FROM bom_changes WHERE apply_request::text = ANY(%s)", (want,)).fetchall()} if want else {}
    # the items of the order rows (what the SKU is)
    order_rows = sorted({r["sheet_row"] for r in rows if r["tab"] == "Order_Log" and r["sheet_row"]})
    names = {r["sheet_row"]: (r["description"] or r["part_number"] or "") for r in conn.execute(
        "SELECT sheet_row, description, part_number FROM order_log_lines WHERE sheet_row = ANY(%s)", (order_rows,)).fetchall()} if order_rows else {}
    ctx = {"names": names, "changes": changes, "orig_of": orig_of}
    out = []
    for rid in [str(x) for x in rids]:
        cs = groups[rid]
        first = cs[0]
        st = {c["status"] for c in cs}
        status = ("saved" if st == {"written"} else "not_saved" if st & {"changed", "failed"} else
                  "unknown" if st & {"unknown"} else "pending" if st & {"pending"} else "saved")
        reason = next((c["reason"] for c in cs if c["reason"]), "")
        written = [c for c in cs if c["status"] == "written" and c["col"]]
        und = [undoer[c["undone_by"]] for c in written if c["undone_by"] in undoer]
        undone = None
        if written and len(und) == len(written):
            undone = {"username": und[0]["username"], "full_name": und[0]["full_name"] or "", "at": und[0]["at"].astimezone().isoformat()}
        s = _story(conn, cs, ctx)
        out.append({
            "request_id": rid, "at": first["at"].astimezone().isoformat(), "username": first["username"],
            "full_name": first["full_name"] or "", "role": first["role"] or "", "ip": _ip(conn, first["username"], first["at"]),
            **s, "ref": first["ref"], "status": status, "reason": reason, "undone": undone,
            "partly_undone": bool(und) and not undone, "undid": orig_of.get(rid) or None,
            "note": next((c["note"] for c in cs if c.get("note") and not c["note"].startswith("Cancelled:")), ""),
            "can_undo": any(c["status"] == "written" and c["undone_by"] is None and c["undo_of"] is None
                            and (c["col"] or (c["field"] == "added" and (c["sheet_row"] or 0) > 0)) for c in cs),
            "cells": [_cell(c) for c in cs]})
    conn.commit()
    return {"actions": out, "people": _people(conn)}


def _ip(conn, username: str, at) -> str:
    """The computer the Save came from: the IP of that user's saving request at that moment (activity log)."""
    r = conn.execute("""SELECT ip FROM activity_log WHERE username = %s AND method = 'POST' AND at BETWEEN %s AND %s
                        ORDER BY abs(extract(epoch FROM at - %s)) LIMIT 1""",
                     (username, at - timedelta(seconds=30), at + timedelta(minutes=5), at)).fetchone()
    return r["ip"] if r else ""


def _people(conn) -> list[dict[str, str]]:
    return [{"username": r["username"], "full_name": r["full_name"] or ""} for r in conn.execute(
        """SELECT DISTINCT e.username, u.full_name FROM sheet_edits e LEFT JOIN users u ON u.username = e.username
           ORDER BY e.username""").fetchall()]
