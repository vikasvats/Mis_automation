"""BOM (bill of materials): the child items that make one BOM parent (a kit / assembly AEE puts together).

The list comes from the "Raw" tab of the AEE BOM / Full Kitting sheet: an admin uploads the sheet as Excel on the BOM
page and the whole list is replaced (the sheet itself is never changed). Raw columns used: Used In FG, FG Code,
Item Name, Item Code, Unit, Quantity (per 1 parent), Cost Per Unit.

Nothing is guessed. When the sheet shows #N/A instead of a code:
  * one item in the ITEM LIST has exactly that part number -> that SKU is used, with a note
    (the sheet's own lookup failed, e.g. the Raw Material tab spells it differently);
  * several SKUs could be meant (the same part number in several makes: 6742-01-4540 = Donaldson / Komatsu / Sure)
    -> the line is kept as "not clear" with those SKUs as candidates, to be fixed in the sheet.

In In/Out (Manual)1 a kit is made by taking its children Out with "BOM" in the reference column; the parent then goes
Out to the client (information only: nothing here writes In/Out)."""

from __future__ import annotations

import io
import math
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from psycopg.types.json import Jsonb

from app.utils import normalize_part_number

COLS = {"parent_name": ("USED IN FG",), "parent_code": ("FG CODE",), "child_name": ("ITEM NAME",),
        "child_code": ("ITEM CODE",), "unit": ("UNIT",), "qty": ("QUANTITY", "QTY"), "cost": ("COST PER UNIT",)}
NEEDED = ("parent_name", "parent_code", "child_name", "child_code", "qty")
MAX_ROWS = 20000


class BomError(ValueError):
    pass


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _bad(v: str) -> bool:
    """Empty, or a sheet error (#N/A, #REF! ...)."""
    return not v or v.startswith("#")


def _num(v: Any) -> Decimal | None:
    t = _text(v).replace(",", "")
    if _bad(t):
        return None
    try:
        d = Decimal(t)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def read_raw(data: bytes) -> list[dict[str, Any]]:
    """The Raw tab of an uploaded .xlsx: one dict per filled row (sheet_row = row number in the tab)."""
    return read_book(data)["raw"]


def _tab_skus(wb, tab: str) -> set[str] | None:
    """The SKUs written in column "SKU" of the FG or Raw Material tab (None: no such tab / column)."""
    name = next((n for n in wb.sheetnames if n.strip().lower() == tab), None)
    if name is None:
        return None
    it = wb[name].iter_rows(values_only=True)
    header = [_text(h).upper() for h in next(it, [])]
    col = next((i for i, h in enumerate(header) if h in ("SKU", "SKU CODE")), None)
    if col is None:
        return None
    out = set()
    for n, row in enumerate(it, start=2):
        if n > 50_000:
            break
        v = _text(row[col]) if col < len(row) else ""
        if v and not _bad(v):
            out.add(v.upper())
    return out


def _last_row(raw: list[dict[str, Any]]) -> int:
    """The last Raw row with Used In FG or Item Name typed (a new BOM is written below it)."""
    return max((r["sheet_row"] for r in raw if _text(r["parent_name"]) or _text(r["child_name"])), default=1)


def _rows_from_values(header: list[Any], rows: list[list[Any]], first_row: int = 2) -> list[dict[str, Any]]:
    """The Raw tab as the BOM sheet's script reads it (header + rows as shown) -> the same dicts as read_book."""
    head = [_text(h).upper() for h in header]
    col = {k: next((i for i, h in enumerate(head) if h in names), None) for k, names in COLS.items()}
    missing = [COLS[k][0].title() for k in NEEDED if col[k] is None]
    if missing:
        raise BomError(f'The Raw tab has no column {", ".join(missing)} in row 1.')
    out = []
    for n, row in enumerate(rows, start=first_row):
        r = {k: (row[col[k]] if col[k] is not None and col[k] < len(row) else None) for k in COLS}
        if not _text(r["parent_name"]) and not _text(r["child_name"]):
            continue
        r["sheet_row"] = n
        out.append(r)
    return out


def read_from_sheet(conn, sheet, username: str = "", force: bool = False) -> dict[str, Any]:
    """Read the BOM sheet through its script (no Excel upload) and replace the list when it changed. Then the BOMs
    saved on the platform that the sheet now has are "in the sheet"."""
    import hashlib
    import json
    from app import bom_change
    from app.stock_sync import _status
    d = sheet.read()
    raw = _rows_from_values(d["header"], d["rows"], int(d.get("first_row") or 2))
    fg = {str(x).strip().upper() for x in d.get("fg") or [] if str(x).strip()}
    rm = {str(x).strip().upper() for x in d.get("rm") or [] if str(x).strip()}
    h = hashlib.sha256(json.dumps([d["header"], d["rows"], sorted(fg), sorted(rm)], default=str).encode()).hexdigest()
    last = conn.execute("SELECT content_hash FROM bom_imports ORDER BY id DESC LIMIT 1").fetchone()
    if not force and last and last["content_hash"] == h:
        conn.commit()
        _status(conn, "bom", last_ok_at=datetime.now(timezone.utc), rows=len(raw), message="unchanged")
        return {"unchanged": True, "lines": len(raw), "changes_in_sheet": 0}
    res = save(conn, parse(conn, raw), username or "(read from the sheet)", "BOM sheet (read by the platform)", fg, rm,
               content_hash=h, last_row=_last_row(raw))
    res["changes_in_sheet"] = bom_change.check_after_import(conn, res["import_id"], username or "(read from the sheet)")
    _status(conn, "bom", last_ok_at=datetime.now(timezone.utc), rows=len(raw), message="")
    return res


def read_book(data: bytes) -> dict[str, Any]:
    """The Raw tab's rows, and the SKUs already in the FG and Raw Material tabs (to tell what a new BOM still needs
    there)."""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise BomError(f"This is not an Excel (.xlsx) file that can be read: {exc}") from None
    try:
        name = next((n for n in wb.sheetnames if n.strip().lower() == "raw"), None)
        if name is None:
            raise BomError(f'The file has no "Raw" tab (it has: {", ".join(wb.sheetnames)}). Upload the AEE BOM / Full Kitting sheet.')
        it = wb[name].iter_rows(values_only=True)
        header = [_text(h).upper() for h in next(it, [])]
        col = {k: next((i for i, h in enumerate(header) if h in names), None) for k, names in COLS.items()}
        missing = [COLS[k][0].title() for k in NEEDED if col[k] is None]
        if missing:
            raise BomError(f'The Raw tab has no column {", ".join(missing)} in row 1.')
        out = []
        for n, row in enumerate(it, start=2):
            if n > MAX_ROWS:
                raise BomError(f"The Raw tab has more than {MAX_ROWS} rows.")
            get = lambda k: row[col[k]] if col[k] is not None and col[k] < len(row) else None  # noqa: E731
            r = {k: get(k) for k in COLS}
            if not _text(r["parent_name"]) and not _text(r["child_name"]):
                continue
            r["sheet_row"] = n
            out.append(r)
        return {"raw": out, "fg": _tab_skus(wb, "fg"), "rm": _tab_skus(wb, "raw material"), "last_row": _last_row(out)}
    finally:
        wb.close()


def _products(conn) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    rows = conn.execute("""SELECT upper(sku) AS sku, part_number, part_number_norm, description, extra->>'MAKE' AS make
                           FROM products WHERE is_active AND coalesce(sku, '') <> ''""").fetchall()
    by_sku, by_norm = {}, {}
    for r in rows:
        by_sku[r["sku"]] = r
        by_norm.setdefault(r["part_number_norm"], []).append(r)
    return by_sku, by_norm


def _resolve(code: str, name: str, by_sku: dict, by_norm: dict) -> tuple[str, list[str], str, str]:
    """(sku or '', candidate SKUs, problem, note) for a code / name pair of the Raw tab."""
    if not _bad(code):
        sku = code.upper()
        return sku, [], "" if sku in by_sku else f"{code} is not in the ITEM LIST", ""
    exact = by_sku.get(name.upper())
    if exact:
        return exact["sku"], [], "", "the sheet shows #N/A: the SKU written as the name was used"
    key = normalize_part_number(name)
    hits = list(by_norm.get(key, [])) if key else []
    if len(hits) == 1:
        return hits[0]["sku"], [], "", f"the sheet shows #N/A: {hits[0]['sku']} is the one item with part no. {name}"
    if not hits and key:   # the part number without its make ending: 6742-01-4540 -> 6742-01-4540.Filter.Sure / .Komatsu ...
        hits = [p for k, ps in by_norm.items() if k.startswith(key) for p in ps
                if (p["part_number"] or "").upper().startswith(name.upper() + ".")]
    cands = sorted({p["sku"] for p in hits})[:10]
    if cands:
        return "", cands, (f"not clear: {', '.join(cands)} {'has' if len(cands) == 1 else 'have'} part no. {name}… "
                           f"(write the SKU with its make in the sheet)"), ""
    return "", [], f"{name} is not in the ITEM LIST (the sheet shows #N/A)", ""


def _ranges(rows: list[int]) -> str:
    return f"{rows[0]}–{rows[-1]}" if len(rows) > 1 else str(rows[0])


def parse(conn, raw_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_sku, by_norm = _products(conn)
    lines, seen, blocks, last_key = [], {}, {}, None
    for r in raw_rows:
        pname, cname = _text(r["parent_name"]), _text(r["child_name"])
        if not pname or not cname:
            continue
        psku, _, pprob, pnote = _resolve(_text(r["parent_code"]), pname, by_sku, by_norm)
        csku, cands, cprob, cnote = _resolve(_text(r["child_code"]), cname, by_sku, by_norm)
        if not csku and psku in cands:   # the name also matches the BOM product itself: never its own child item
            cands = [c for c in cands if c != psku]
            if not cands:
                cprob = (f"{cname} only matches the BOM product itself ({psku}): write the child item's SKU in the sheet")
            else:
                cprob = (f"not clear: {', '.join(cands)} {'has' if len(cands) == 1 else 'have'} part no. {cname}… "
                         f"(write the SKU with its make in the sheet)")
        qty = _num(r["qty"])
        problems = [p for p in ("parent: " + pprob if pprob else "", cprob, "" if qty and qty > 0 else "no quantity") if p]
        notes = [n for n in ("parent: " + pnote if pnote else "", cnote) if n]
        key = psku or "name:" + pname.upper()
        seen[key] = seen.get(key, 0) + 1
        if key != last_key:   # a new group of rows; the same parent again later = written twice
            blocks[key] = blocks.get(key, 0) + 1
        last_key = key
        lines.append({"parent_sku": psku, "parent_name": pname, "line_no": seen[key], "child_sku": csku, "child_name": cname,
                      "qty": qty, "unit": _text(r["unit"]) if not _bad(_text(r["unit"])) else "", "sheet_cost": _num(r["cost"]),
                      "sheet_row": r["sheet_row"], "candidates": cands, "problems": problems, "note": "; ".join(notes),
                      "key": key, "block": blocks[key]})
    if not lines:
        raise BomError("The Raw tab has no BOM rows (Used In FG + Item Name).")
    # a BOM written more than once: which group is right is not known -> to fix in the sheet (both groups are kept)
    for key in (k for k, n in blocks.items() if n > 1):
        mine = [ln for ln in lines if ln["key"] == key]
        groups = [_ranges([ln["sheet_row"] for ln in mine if ln["block"] == b]) for b in range(1, blocks[key] + 1)]
        msg = f"this BOM is written {blocks[key]} times in the Raw tab (rows {', '.join(groups)}): keep only one in the sheet"
        for ln in mine:
            ln["problems"].append(msg)
    for ln in lines:
        ln["problem"] = "; ".join(ln.pop("problems"))
        ln.pop("key")
    return lines


def save(conn, lines: list[dict[str, Any]], username: str, file_name: str,
         fg: set[str] | None = None, rm: set[str] | None = None, content_hash: str | None = None,
         last_row: int | None = None) -> dict[str, Any]:
    """Replace the whole BOM list with these lines (one transaction)."""
    parents = {(ln["parent_sku"] or "name:" + ln["parent_name"].upper()) for ln in lines}
    problems = sum(1 for ln in lines if ln["problem"])
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(7001)")   # one list replace at a time (timed read, upload, write)
        imp = conn.execute("""INSERT INTO bom_imports (username, file_name, parents, lines, problems, fg_skus, rm_skus,
                                                       content_hash, last_row)
                              VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, at""",
                           (username, file_name[:200], len(parents), len(lines), problems,
                            Jsonb(sorted(fg)) if fg is not None else None, Jsonb(sorted(rm)) if rm is not None else None,
                            content_hash, last_row)).fetchone()
        conn.execute("DELETE FROM bom_lines")
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO bom_lines (import_id, parent_sku, parent_name, line_no, child_sku, child_name, qty, unit,
                                   sheet_cost, sheet_row, candidates, problem, note, block)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                            [(imp["id"], ln["parent_sku"], ln["parent_name"], ln["line_no"], ln["child_sku"], ln["child_name"], ln["qty"],
                              ln["unit"], ln["sheet_cost"], ln["sheet_row"], Jsonb(ln["candidates"]), ln["problem"], ln["note"],
                              ln["block"]) for ln in lines])
    return {"import_id": imp["id"], "parents": len(parents), "lines": len(lines), "problems": problems,
            "problem_lines": [{"sheet_row": ln["sheet_row"], "parent": ln["parent_name"], "child": ln["child_name"],
                               "problem": ln["problem"], "candidates": ln["candidates"]} for ln in lines if ln["problem"]][:200]}


def import_xlsx(conn, data: bytes, username: str, file_name: str) -> dict[str, Any]:
    """Replace the list from the uploaded sheet, then mark the BOMs made / changed on the platform that the sheet now
    has exactly ("in the sheet": Make kit uses them from now on)."""
    from app import bom_change
    book = read_book(data)
    res = save(conn, parse(conn, book["raw"]), username, file_name, book["fg"], book["rm"], last_row=book["last_row"])
    res["changes_in_sheet"] = bom_change.check_after_import(conn, res["import_id"], username)
    return res


# ---------------------------------------------------------------- reading
def last_import(conn) -> dict[str, Any] | None:
    r = conn.execute("SELECT id, at, username, file_name, parents, lines, problems FROM bom_imports ORDER BY id DESC LIMIT 1").fetchone()
    return {**r, "at": r["at"].isoformat()} if r else None


def parent_skus(conn) -> list[str]:
    return [r["parent_sku"] for r in conn.execute(
        "SELECT DISTINCT parent_sku FROM bom_lines WHERE parent_sku <> '' ORDER BY parent_sku").fetchall()]


def _info(conn, skus: set[str]) -> tuple[dict[str, dict], dict[str, Decimal | None]]:
    from app.stock_sync import stock_for
    keys = sorted(s for s in skus if s)
    prods = {r["sku"]: r for r in conn.execute(
        """SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description, extra->>'MAKE' AS make,
                  extra->>'LOCATION' AS location, unit
           FROM products WHERE is_active AND upper(sku) = ANY(%s) ORDER BY upper(sku), id DESC""", (keys,)).fetchall()} if keys else {}
    try:
        stock = stock_for(conn, keys)
    except Exception:
        conn.rollback()
        stock = {}
    return prods, stock


def _num_out(v: Decimal | None) -> float | None:
    return None if v is None else float(v)


def parents(conn) -> list[dict[str, Any]]:
    """Every BOM parent with its children, the stock now, and how many could be made from the children's stock."""
    lines = conn.execute("SELECT * FROM bom_lines ORDER BY parent_sku = '', parent_sku, parent_name, line_no").fetchall()
    skus = {ln["parent_sku"] for ln in lines} | {ln["child_sku"] for ln in lines} | {c for ln in lines for c in ln["candidates"]}
    prods, stock = _info(conn, skus)
    out: dict[str, dict] = {}
    for ln in lines:
        key = ln["parent_sku"] or "name:" + ln["parent_name"].upper()
        p = out.get(key)
        if p is None:
            pr = prods.get(ln["parent_sku"], {})
            p = out[key] = {"sku": ln["parent_sku"], "name": ln["parent_name"], "part_number": pr.get("part_number"),
                            "description": pr.get("description"), "make": pr.get("make"),
                            "stock": _num_out(stock.get(ln["parent_sku"])), "children": [], "problems": 0}
        cp = prods.get(ln["child_sku"], {})
        st = stock.get(ln["child_sku"]) if ln["child_sku"] else None
        p["children"].append({
            "sku": ln["child_sku"], "name": ln["child_name"], "qty": _num_out(ln["qty"]), "unit": ln["unit"] or cp.get("unit") or "",
            "part_number": cp.get("part_number"), "description": cp.get("description"), "make": cp.get("make"),
            "location": cp.get("location"), "stock": _num_out(st), "sheet_row": ln["sheet_row"], "problem": ln["problem"],
            "note": ln["note"], "block": ln["block"],
            "enough_for": (max(0, math.floor(Decimal(st) / ln["qty"])) if st is not None and ln["qty"] and ln["qty"] > 0 else None),
            "candidates": [{"sku": c, "part_number": prods.get(c, {}).get("part_number"), "make": prods.get(c, {}).get("make"),
                            "stock": _num_out(stock.get(c))} for c in ln["candidates"]]})
        if ln["problem"]:
            p["problems"] += 1
    for p in out.values():
        p["blocks"] = max(c["block"] for c in p["children"])
        # the same child twice in one BOM: its quantities together; a BOM written twice in the sheet: not known
        need: dict[str, Decimal] = {}
        have: dict[str, Decimal] = {}
        unknown = p["blocks"] > 1
        for c in p["children"]:
            if not c["sku"] or c["qty"] is None or c["qty"] <= 0 or c["stock"] is None:
                unknown = True
            else:   # exact decimals: 0.3 / 0.1 must be 3, not 2
                need[c["sku"]] = need.get(c["sku"], Decimal(0)) + Decimal(str(c["qty"]))
                have[c["sku"]] = Decimal(str(c["stock"]))
        p["can_make"] = None if unknown or not need else max(0, min(math.floor(have[s] / q) for s, q in need.items()))
    return list(out.values())


def products(conn, q: str = "", only: str = "all", limit: int = 100, offset: int = 0) -> dict[str, Any]:
    """The item list (ITEM LIST copy) with what each SKU is in the BOMs: a parent, and / or a child of which parents."""
    where, args = ["p.is_active", "coalesce(p.sku, '') <> ''"], []
    q = q.strip()
    if q:
        where.append("(upper(p.sku) LIKE %s OR p.part_number ILIKE %s OR p.description ILIKE %s OR p.part_number_norm LIKE %s)")
        args += [q.upper() + "%", f"%{q}%", f"%{q}%", f"%{normalize_part_number(q) or q.upper()}%"]
    if only == "parents":
        where.append("upper(p.sku) IN (SELECT parent_sku FROM bom_lines)")
    elif only == "children":
        where.append("upper(p.sku) IN (SELECT child_sku FROM bom_lines)")
    sql_where = " AND ".join(where)
    total = conn.execute(f"SELECT count(*) AS n FROM products p WHERE {sql_where}", args).fetchone()["n"]
    rows = conn.execute(f"""SELECT upper(p.sku) AS sku, p.part_number, p.description, p.extra->>'MAKE' AS make,
                                   p.extra->>'LOCATION' AS location, p.unit
                            FROM products p WHERE {sql_where}
                            ORDER BY length(p.sku), upper(p.sku) LIMIT %s OFFSET %s""", args + [limit, offset]).fetchall()
    skus = [r["sku"] for r in rows]
    from app.stock_sync import stock_for
    try:
        stock = stock_for(conn, skus)
    except Exception:
        conn.rollback()
        stock = {}
    par = {r["parent_sku"]: r["n"] for r in conn.execute(
        "SELECT parent_sku, count(*) AS n FROM bom_lines WHERE parent_sku = ANY(%s) GROUP BY parent_sku", (skus,)).fetchall()}
    used: dict[str, list[str]] = {}
    for r in conn.execute("""SELECT DISTINCT child_sku, parent_sku, parent_name FROM bom_lines WHERE child_sku = ANY(%s)
                             ORDER BY parent_sku""", (skus,)).fetchall():
        used.setdefault(r["child_sku"], []).append(r["parent_sku"] or r["parent_name"])
    return {"total": total, "products": [{**r, "stock": _num_out(stock.get(r["sku"])), "bom_children": par.get(r["sku"], 0),
                                          "used_in": used.get(r["sku"], [])} for r in rows]}
