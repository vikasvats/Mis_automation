"""New BOMs and changes to a BOM, made on the platform (the user's answers, 2026-12-04).

* Staff save them; no admin approval.
* The AEE BOM / Full Kitting sheet stays the source. With its script (BomApi.gs, BOM_SCRIPT_URL) the platform writes a
  saved BOM there itself (write_to_sheet); without it, it shows what to add by hand:
    1. FG tab: the parent SKU in column B (column A, the name, fills itself from the ITEM LIST);
    2. Raw Material tab: each child SKU in column B and its unit in column D (column A fills itself);
    3. Raw tab: for a change, columns A, C, F of this BOM's old rows cleared (rows never deleted); then one row per
       child item: A Used In FG, C Item Name, F Quantity. Columns B, D, E, G, H are NEVER typed: each is one formula
       in row 1 for the whole column, finding the codes by name (A in the FG tab, C in the Raw Material tab).
  The names are the ITEM LIST part numbers, as the FG and Raw Material tabs show them. Two SKUs with the same part no.
  in a tab = the lookup may give the wrong one: told on the card, refused by the script.
* Make kit uses only the sheet's BOM. A change becomes "in the sheet" when the sheet (read or uploaded) has the same
  child items and quantities for that parent; until then the sheet's old BOM (if any) is still used.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

MAX_CHILDREN = 80
MAX_QTY = Decimal(100_000)


class ChangeError(ValueError):
    pass


# ---------------------------------------------------------------- the sheet's BOMs (the last upload)
def _key(parent_sku: str, parent_name: str) -> str:
    return parent_sku or "name:" + parent_name.upper()


def sheet_boms(conn) -> dict[str, dict[str, Any]]:
    """{key: {parent_sku, parent_name, lines, rows, ok}} from bom_lines. ok = every line clear, written once."""
    out: dict[str, dict[str, Any]] = {}
    for ln in conn.execute("SELECT * FROM bom_lines ORDER BY sheet_row").fetchall():
        k = _key(ln["parent_sku"], ln["parent_name"])
        b = out.setdefault(k, {"parent_sku": ln["parent_sku"], "parent_name": ln["parent_name"], "lines": [], "rows": [],
                               "ok": True})
        b["lines"].append({"sku": ln["child_sku"], "name": ln["child_name"], "qty": ln["qty"], "unit": ln["unit"],
                           "sheet_row": ln["sheet_row"], "problem": ln["problem"], "candidates": ln["candidates"],
                           "block": ln["block"]})
        b["rows"].append(ln["sheet_row"])
        if ln["problem"] or ln["block"] > 1 or not ln["child_sku"] or not ln["qty"] or ln["qty"] <= 0:
            b["ok"] = False
    return out


def _qty_map(lines: list[dict[str, Any]]) -> dict[str, Decimal]:
    m: dict[str, Decimal] = {}
    for ln in lines:
        if ln.get("sku"):
            m[ln["sku"].upper()] = m.get(ln["sku"].upper(), Decimal(0)) + Decimal(str(ln["qty"] or 0))
    return m


def _ranges(rows: list[int]) -> list[str]:
    """[5, 6, 7, 10] -> ["5–7", "10"]"""
    out, start, prev = [], None, None
    for r in sorted(set(rows)):
        if start is None:
            start = prev = r
        elif r == prev + 1:
            prev = r
        else:
            out.append(f"{start}–{prev}" if prev != start else str(start))
            start = prev = r
    if start is not None:
        out.append(f"{start}–{prev}" if prev != start else str(start))
    return out


def _products(conn, skus: set[str]) -> dict[str, dict[str, Any]]:
    keys = sorted(s.upper() for s in skus if s)
    if not keys:
        return {}
    return {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra->>'MAKE' AS make, unit
           FROM products WHERE is_active AND upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC""", (keys,)).fetchall()}


def _num(v: Any) -> Decimal:
    try:
        d = Decimal(str(v).strip().replace(",", ""))
    except (InvalidOperation, AttributeError):
        raise ChangeError(f"{v!r} is not a quantity.") from None
    if not d.is_finite():
        raise ChangeError(f"{v!r} is not a quantity.")
    return d


def _out(d: Decimal | None) -> float | None:
    return None if d is None else float(d)


# ---------------------------------------------------------------- save / cancel
def save(conn, body: dict[str, Any], username: str) -> dict[str, Any]:
    """A new BOM, or a change to the BOM of this parent (from the sheet, or one still waiting to be pasted).
    body: parent_sku, lines [{sku, qty, unit}], note, sheet_key (the sheet BOM it replaces when that one has no SKU)."""
    psku = str(body.get("parent_sku") or "").strip().upper()
    if not psku:
        raise ChangeError("Choose the BOM product (the parent SKU).")
    raw = body.get("lines") or []
    if not raw:
        raise ChangeError("Add at least one child item.")
    if len(raw) > MAX_CHILDREN:
        raise ChangeError(f"A BOM can have at most {MAX_CHILDREN} child items.")
    skus = {psku} | {str(x.get("sku") or "").strip().upper() for x in raw}
    prods = _products(conn, skus)
    if psku not in prods:
        raise ChangeError(f"{psku} is not in the ITEM LIST. Add the new BOM product to the ITEM LIST first "
                          f"(the platform never makes SKUs); it is read here within 30 minutes.")
    lines, seen = [], set()
    for i, x in enumerate(raw, start=1):
        sku = str(x.get("sku") or "").strip().upper()
        if not sku:
            raise ChangeError(f"Child item {i}: choose an ITEM LIST SKU.")
        if sku not in prods:
            raise ChangeError(f"Child item {i}: {sku} is not in the ITEM LIST.")
        if sku == psku:
            raise ChangeError(f"{sku} can't be a child item of itself.")
        if sku in seen:
            raise ChangeError(f"{sku} is in the list twice: write it once with the total quantity.")
        seen.add(sku)
        qty = _num(x.get("qty"))
        if qty <= 0 or qty > MAX_QTY:
            raise ChangeError(f"{sku}: the quantity per 1 BOM product must be more than 0 (up to {MAX_QTY}).")
        if qty != qty.quantize(Decimal("0.001")):
            raise ChangeError(f"{sku}: at most 3 decimals in the quantity.")
        unit = " ".join(str(x.get("unit") or "").split())[:20] or (prods[sku]["unit"] or "").strip()[:20] or "Nos"
        lines.append({"sku": sku, "qty": _fmt_qty(qty), "unit": unit})
    note = " ".join(str(body.get("note") or "").split())[:300]

    sheet = sheet_boms(conn)
    waiting = {r["parent_sku"]: r for r in conn.execute(
        "SELECT * FROM bom_changes WHERE status = 'waiting'").fetchall()}
    # a child that is itself a BOM product made with this parent: a loop
    for s in seen:
        kids = set(_qty_map(sheet.get(s, {}).get("lines", []))) | {x["sku"] for x in (waiting.get(s) or {}).get("lines", [])}
        if psku in kids:
            raise ChangeError(f"{s} is itself made with {psku}: one can't be a child item of the other.")
    sheet_key = str(body.get("sheet_key") or "").strip()
    if sheet_key.lower().startswith("name:"):   # the page sends the name as the sheet writes it
        sheet_key = "name:" + sheet_key[5:].upper()
    if sheet_key and sheet_key != psku:
        if sheet_key not in sheet:
            raise ChangeError("That BOM is not in the sheet any more: reload the page.")
        if psku in sheet:
            raise ChangeError(f"{psku} already has its own BOM in the sheet (rows {', '.join(_ranges(sheet[psku]['rows']))}): "
                              f"change that one.")
    elif psku in sheet:
        sheet_key = psku
    else:
        sheet_key = ""
    old = sheet.get(sheet_key) if sheet_key else None
    w = waiting.get(psku)
    if old and sheet_key == psku and old["ok"] and _qty_map(old["lines"]) == _qty_map(lines):
        raise ChangeError("These are the same child items and quantities as in the sheet: nothing to change."
                          + (" To drop the change saved before, use “Cancel this change” in New / changed BOMs." if w else ""))
    kind = "change" if sheet_key else "new"

    try:
        cid, action = _write(conn, w, psku, sheet_key, kind, lines, note, username)
    except psycopg.errors.UniqueViolation:
        conn.rollback()      # someone saved a BOM of this product a moment ago
        raise ChangeError(f"Someone has just saved a BOM of {psku}: reload the page and change that one.") from None
    conn.commit()
    return describe(conn, cid)


def _write(conn, w, psku, sheet_key, kind, lines, note, username) -> tuple[int, str]:
    with conn.transaction():
        if w:
            conn.execute("""UPDATE bom_changes SET lines = %s, note = %s, sheet_key = %s, kind = %s, updated_by = %s,
                                   updated_at = now() WHERE id = %s""", (Jsonb(lines), note, sheet_key, kind, username, w["id"]))
            cid, action = w["id"], "changed"
        else:
            cid = conn.execute("""INSERT INTO bom_changes (parent_sku, sheet_key, kind, lines, note, created_by, updated_by)
                                  VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                               (psku, sheet_key, kind, Jsonb(lines), note, username, username)).fetchone()["id"]
            action = "created"
        conn.execute("INSERT INTO bom_change_log (change_id, username, action, lines) VALUES (%s, %s, %s, %s)",
                     (cid, username, action, Jsonb(lines)))
    return cid, action


def cancel(conn, change_id: int, username: str) -> dict[str, Any]:
    with conn.transaction():
        r = conn.execute("""UPDATE bom_changes SET status = 'cancelled', closed_by = %s, closed_at = now()
                            WHERE id = %s AND status = 'waiting' RETURNING id""", (username, change_id)).fetchone()
        if not r:
            raise ChangeError("This BOM change is not waiting any more (already in the sheet or cancelled): reload the page.")
        conn.execute("INSERT INTO bom_change_log (change_id, username, action) VALUES (%s, %s, 'cancelled')", (change_id, username))
    conn.commit()
    return {"ok": True}


def check_after_import(conn, import_id: int, username: str) -> int:
    """After an upload: the waiting changes the sheet now has exactly (same child items, same quantities, nothing to
    fix) are "in the sheet". Returns how many."""
    sheet = sheet_boms(conn)
    done = 0
    with conn.transaction():
        for w in conn.execute("SELECT * FROM bom_changes WHERE status = 'waiting' ORDER BY id").fetchall():
            b = sheet.get(w["parent_sku"])
            # a sheet BOM that had no SKU: its old rows must be gone too (else the sheet has it twice)
            left = w["sheet_key"].startswith("name:") and w["sheet_key"] in sheet
            if b and b["ok"] and not left and _qty_map(b["lines"]) == _qty_map(w["lines"]):
                conn.execute("""UPDATE bom_changes SET status = 'in_sheet', closed_by = %s, closed_at = now(), closed_import = %s
                                WHERE id = %s""", (username, import_id, w["id"]))
                conn.execute("INSERT INTO bom_change_log (change_id, username, action) VALUES (%s, %s, 'in the sheet')",
                             (w["id"], username))
                done += 1
    conn.commit()
    return done


# ---------------------------------------------------------------- what to paste into the sheet
def _fmt_qty(q: Any) -> str:
    d = Decimal(str(q))
    return str(d.to_integral()) if d == d.to_integral() else str(d.normalize())


def describe(conn, change_id: int, sheet: dict | None = None, imp: dict | None = None) -> dict[str, Any]:
    w = conn.execute("SELECT * FROM bom_changes WHERE id = %s", (change_id,)).fetchone()
    if not w:
        raise ChangeError("No such BOM change.")
    sheet = sheet if sheet is not None else sheet_boms(conn)
    if imp is None:
        imp = conn.execute("SELECT id, at, fg_skus, rm_skus FROM bom_imports ORDER BY id DESC LIMIT 1").fetchone()
    lines = w["lines"]
    prods = _products(conn, {w["parent_sku"]} | {x["sku"] for x in lines})
    par = prods.get(w["parent_sku"], {})
    pname = par.get("part_number") or w["parent_sku"]
    fg = set(imp["fg_skus"]) if imp and imp["fg_skus"] is not None else None
    rm = set(imp["rm_skus"]) if imp and imp["rm_skus"] is not None else None
    children = []
    for x in lines:
        p = prods.get(x["sku"], {})
        children.append({"sku": x["sku"], "qty": float(Decimal(x["qty"])), "unit": x["unit"],
                         "part_number": p.get("part_number") or "", "description": p.get("description") or "",
                         "make": p.get("make") or "", "in_rm": None if rm is None else x["sku"] in rm})
    old = sheet.get(w["sheet_key"]) if w["sheet_key"] else None
    # what the sheet has now for this parent (the change is done when it matches)
    now = sheet.get(w["parent_sku"]) or old
    diff = []
    if now:
        a, b = _qty_map(now["lines"]), _qty_map(lines)
        for s in list(b) + [s for s in a if s not in b]:
            if s not in a:
                diff.append({"sku": s, "was": None, "now": _out(b[s]), "what": "added"})
            elif s not in b:
                diff.append({"sku": s, "was": _out(a[s]), "now": None, "what": "removed"})
            elif a[s] != b[s]:
                diff.append({"sku": s, "was": _out(a[s]), "now": _out(b[s]), "what": "quantity"})
        unclear = [ln for ln in now["lines"] if not ln["sku"]]
        for ln in unclear:
            diff.append({"sku": "", "name": ln["name"], "was": _out(ln["qty"]), "now": None, "what": "not clear in the sheet"})
    raw_rows = [[pname, w["parent_sku"], c["part_number"] or c["sku"], c["sku"], c["unit"], _fmt_qty(c["qty"])] for c in children]
    clashes = _clashes(conn, w["parent_sku"], pname, children, fg, rm)
    rm_rows = [[c["sku"], "", c["unit"]] for c in children if c["in_rm"] is not True]
    log = conn.execute("SELECT at, username, action FROM bom_change_log WHERE change_id = %s ORDER BY id", (change_id,)).fetchall()
    return {
        "id": w["id"], "parent_sku": w["parent_sku"], "parent_name": pname, "description": par.get("description") or "",
        "make": par.get("make") or "", "kind": w["kind"], "status": w["status"], "note": w["note"], "sheet_key": w["sheet_key"],
        "created_by": w["created_by"], "created_at": w["created_at"].isoformat(), "updated_by": w["updated_by"],
        "updated_at": w["updated_at"].isoformat(), "closed_by": w["closed_by"],
        "closed_at": w["closed_at"].isoformat() if w["closed_at"] else None,
        "applied_by": w["applied_by"], "applied_at": w["applied_at"].isoformat() if w["applied_at"] else None,
        "apply_rows": w["apply_rows"], "apply_error": w["apply_error"], "apply_pending": w["apply_request"] is not None,
        "children": children,
        "sheet": {"has": bool(now), "rows": _ranges(now["rows"]) if now else [], "ok": bool(now and now["ok"]),
                  "name": now["parent_name"] if now else ""},
        "diff": diff,
        "steps": {
            "fg": {"sku": w["parent_sku"], "name": pname, "there": None if fg is None else w["parent_sku"] in fg},
            "rm": [{"sku": c["sku"], "name": c["part_number"], "unit": c["unit"], "there": c["in_rm"]} for c in children],
            "delete_rows": _ranges((old["rows"] if old else []) + (sheet[w["parent_sku"]]["rows"]
                                   if w["parent_sku"] in sheet and sheet.get(w["parent_sku"]) is not old else [])),
            "raw_tsv": "\n".join("\t".join(r) for r in raw_rows),
            "rm_tsv": "\n".join("\t".join(r) for r in rm_rows),
            "raw_rows": raw_rows,
            # paste by hand: only columns A, C and F of the Raw tab (B, D, E, G, H are column formulas)
            "raw_a": "\n".join(r[0] for r in raw_rows), "raw_c": "\n".join(r[2] for r in raw_rows),
            "raw_f": "\n".join(r[5] for r in raw_rows), "clashes": clashes,
            "read_tabs": fg is not None,
        },
        "history": [{"at": h["at"].isoformat(), "username": h["username"], "action": h["action"]} for h in log],
    }


def _nkey(name: Any) -> str:
    return " ".join(str(name or "").split()).upper()


def _clashes(conn, psku: str, pname: str, children: list[dict[str, Any]], fg: set | None, rm: set | None) -> list[str]:
    """The sheet finds the codes by name (Raw A in the FG tab, Raw C in the Raw Material tab): another SKU with the
    same part no. in that tab means the sheet may show the wrong SKU. Told before writing (the script refuses it too)."""
    names = [(psku, pname, fg, "FG")] + [(c["sku"], c["part_number"], rm, "Raw Material") for c in children]
    keys = sorted({_nkey(n) for _, n, _, _ in names if n})
    same: dict[str, list[str]] = {}
    for r in conn.execute("SELECT DISTINCT upper(sku) AS sku, part_number FROM products WHERE is_active AND upper(trim(part_number)) = ANY(%s)",
                          (keys,)).fetchall():
        same.setdefault(_nkey(r["part_number"]), []).append(r["sku"])
    out, kids = [], {}
    for sku, name, tab, label in names:
        k = _nkey(name)
        if not k:
            out.append(f"{sku} has no part no. in the ITEM LIST: the sheet can't find it by name")
            continue
        if label == "Raw Material":
            if k in kids and kids[k] != sku:
                out.append(f"{sku} and {kids[k]} have the same part no. “{name}”: the sheet can't tell them apart")
            kids[k] = sku
        others = sorted(o for o in set(same.get(k, [])) if o != sku and (tab is None or o in tab))
        if others:
            out.append(f"{', '.join(others)} {'has' if len(others) == 1 else 'have'} the same part no. “{name}” as {sku}"
                       f"{' (if in the ' + label + ' tab)' if tab is None else ' in the ' + label + ' tab'}: the sheet finds "
                       f"codes by name and may show the wrong SKU. Make the part no. different in the ITEM LIST first (e.g. add the make)")
    return out


def listing(conn, days: int = 30) -> dict[str, Any]:
    """Waiting changes (the oldest first), then the ones closed in the last `days` days."""
    ids = [r["id"] for r in conn.execute(
        """SELECT id FROM bom_changes WHERE status = 'waiting' OR closed_at > now() - make_interval(days => %s)
           ORDER BY status <> 'waiting', CASE WHEN status = 'waiting' THEN created_at END, closed_at DESC LIMIT 200""",
        (days,)).fetchall()]
    sheet = sheet_boms(conn)
    imp = conn.execute("SELECT id, at, fg_skus, rm_skus FROM bom_imports ORDER BY id DESC LIMIT 1").fetchone()
    out = [describe(conn, i, sheet, imp) for i in ids]
    conn.commit()
    from app.bom_sheet import configured
    return {"changes": out, "waiting": sum(1 for c in out if c["status"] == "waiting"),
            "last_upload": imp["at"].isoformat() if imp else None, "sheet_connected": configured()}


def waiting_by_parent(conn) -> dict[str, dict[str, Any]]:
    """{parent_sku: {id, by, at}} of the changes not in the sheet yet (the BOM page and Make kit show a note)."""
    return {r["parent_sku"]: {"id": r["id"], "by": r["updated_by"] or r["created_by"], "at": r["updated_at"].isoformat(),
                              "kind": r["kind"]}
            for r in conn.execute("SELECT * FROM bom_changes WHERE status = 'waiting'").fetchall()}


# ---------------------------------------------------------------- written by the BOM sheet's script (option a)
BOM_TABS = {"Raw": "BOM Raw", "FG": "BOM FG", "Raw Material": "BOM Raw Material"}   # sheet tab -> sheet_edits.tab


def _plan(conn, w: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
    """What the script writes: the old rows to clear (checked: Used In FG, Item Name, Quantity as read), the rows to
    append below the last filled row, the parent for FG, the children for Raw Material."""
    imp = conn.execute("SELECT last_row FROM bom_imports ORDER BY id DESC LIMIT 1").fetchone()
    if not imp or imp["last_row"] is None:
        raise ChangeError("The BOM sheet has not been read yet: press “Read the sheet now” first.")
    keys = [k for k in {w["sheet_key"], w["parent_sku"]} if k]
    old = conn.execute("""SELECT sheet_row, parent_name, child_name, qty FROM bom_lines
                          WHERE (parent_sku <> '' AND parent_sku = ANY(%s)) OR ('name:' || upper(parent_name)) = ANY(%s)
                          ORDER BY sheet_row""", (keys, keys)).fetchall()
    clear = [{"row": r["sheet_row"], "expect": {"A": r["parent_name"], "C": r["child_name"],
                                                "F": _fmt_qty(r["qty"]) if r["qty"] is not None else ""}} for r in old]
    return {"parent_sku": w["parent_sku"], "parent_name": d["parent_name"], "clear": clear, "start_row": imp["last_row"] + 1,
            "children": [{"sku": c["sku"], "name": c["part_number"], "qty": _fmt_qty(c["qty"]), "unit": c["unit"]}
                         for c in d["children"]]}


def write_to_sheet(conn, sheet, change_id: int, username: str) -> dict[str, Any]:
    """Write one waiting BOM into the BOM sheet (the sheet is read first, and again after), log every cell in the
    Edit history. A retry after a lost answer uses the same request id: never written twice."""
    import uuid

    from app import bom
    from app.bom_sheet import BomSheetError, BomSheetNoAnswer
    w = conn.execute("SELECT * FROM bom_changes WHERE id = %s", (change_id,)).fetchone()
    conn.commit()
    if not w:
        raise ChangeError("No such BOM change.")
    # a write whose answer was lost is still logged when a sheet read marked the BOM done meanwhile
    logged = w["apply_request"] is not None and conn.execute(
        "SELECT 1 FROM sheet_edits WHERE request_id = %s LIMIT 1", (w["apply_request"],)).fetchone() is not None
    if w["status"] != "waiting" and (w["apply_request"] is None or logged):
        return describe(conn, change_id)
    if w["apply_request"] is None:
        # a new write: the sheet as it is now (rows to clear, where to append); it may already have this BOM
        try:
            bom.read_from_sheet(conn, sheet, username)
        except BomSheetError as exc:
            raise ChangeError(f"The BOM sheet could not be read, nothing was written: {exc}") from None
        w = conn.execute("SELECT * FROM bom_changes WHERE id = %s", (change_id,)).fetchone()
        if w["status"] != "waiting":
            conn.commit()
            return describe(conn, change_id)
        rid = uuid.uuid4()
        conn.execute("UPDATE bom_changes SET apply_request = %s WHERE id = %s", (rid, change_id))
        conn.commit()
    else:
        rid = w["apply_request"]
    plan = _plan(conn, w, describe(conn, change_id))
    try:
        ans = sheet.apply(str(rid), plan)
    except BomSheetNoAnswer as exc:
        conn.execute("UPDATE bom_changes SET apply_error = %s WHERE id = %s", (f"no answer: {exc}"[:500], change_id))
        conn.commit()
        raise ChangeError(f"{exc}. It may or may not be written: press “Write to the sheet” again (it is never written "
                          "twice).") from None
    except BomSheetError as exc:
        conn.execute("UPDATE bom_changes SET apply_request = NULL, apply_error = %s WHERE id = %s", (str(exc)[:500], change_id))
        conn.commit()
        raise ChangeError(f"Not written: {exc}") from None
    if w["status"] != "waiting" and ans.get("status") != "ok":
        # the lost write never reached the sheet (the BOM got there another way): nothing to log
        conn.execute("UPDATE bom_changes SET apply_request = NULL WHERE id = %s", (change_id,))
        conn.commit()
        return describe(conn, change_id)
    if ans.get("status") == "problem":
        why = "; ".join(str(m) for m in ans.get("problems") or [])
        conn.execute("UPDATE bom_changes SET apply_request = NULL, apply_error = %s WHERE id = %s", (why[:500], change_id))
        conn.commit()
        raise ChangeError("Nothing was written: " + (why[:600] or "the BOM sheet refused it") + ".")
    if ans.get("status") == "changed":
        why = "; ".join(str(m) for m in ans.get("mismatches") or [])
        conn.execute("UPDATE bom_changes SET apply_request = NULL, apply_error = %s WHERE id = %s", (why[:500], change_id))
        conn.commit()
        try:
            bom.read_from_sheet(conn, sheet, username, force=True)
        except BomSheetError:
            conn.rollback()
        raise ChangeError("Nothing was written: the BOM sheet was changed meanwhile (" + (why[:300] or "rows moved") +
                          "). It was read again: check the BOM and press “Write to the sheet” again.")
    if ans.get("status") != "ok":
        raise ChangeError("The BOM sheet gave an unexpected answer; nothing is known to be written.")
    # the Edit history: every cell (old -> new), once (a retry gets the same answer back)
    with conn.transaction():
        # a second press while the first write was running gets the same answer back: logged once, told once
        if not conn.execute("SELECT 1 FROM sheet_edits WHERE request_id = %s LIMIT 1", (rid,)).fetchone():
            for c in ans.get("cells") or []:
                conn.execute("""INSERT INTO sheet_edits (username, request_id, tab, sheet_row, col, field, ref, sku, old_value,
                                                         new_value, status)
                                VALUES (%s, %s, %s, %s, %s, 'bom', %s, %s, %s, %s, 'written')""",
                             (username, rid, BOM_TABS.get(c.get("tab"), "BOM " + str(c.get("tab"))), int(c["row"]),
                              str(c["col"]), w["parent_sku"], w["parent_sku"], str(c.get("old", ""))[:500],
                              str(c.get("new", ""))[:500]))
            first, n = int(ans.get("first_row") or 0), int(ans.get("rows") or 0)
            conn.execute("""UPDATE bom_changes SET applied_by = %s, applied_at = now(), apply_error = '', apply_rows = %s
                            WHERE id = %s""", (username, f"{first}–{first + n - 1}" if n > 1 else str(first), change_id))
            conn.execute("INSERT INTO bom_change_log (change_id, username, action) VALUES (%s, %s, 'written to the sheet')",
                         (change_id, username))
    conn.commit()
    try:   # read it back: the sheet now has it -> "in the sheet", Make kit uses it
        bom.read_from_sheet(conn, sheet, username)
    except Exception:
        conn.rollback()
    return describe(conn, change_id)


def undone(conn, request_id, username: str) -> None:
    """An Undo of a write from the Edit history: that BOM change is no longer in the sheet (cancelled)."""
    w = conn.execute("SELECT id, status FROM bom_changes WHERE apply_request = %s", (request_id,)).fetchone()
    if not w:
        return
    conn.execute("""UPDATE bom_changes SET status = 'cancelled', closed_by = %s, closed_at = now() WHERE id = %s""",
                 (username, w["id"]))
    conn.execute("INSERT INTO bom_change_log (change_id, username, action) VALUES (%s, %s, 'undone in the sheet')",
                 (w["id"], username))
