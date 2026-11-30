"""Make kit (BOM page): put a BOM parent together from its child items, the way the staff do it by hand (the user's
process, 2026-11-30):

  1. the child items go Out in In/Out (Manual)1, one row each, with "BOM" in P.O. NUMBER (column J);
  2. then the parent comes In through In/Out (Form) (Timestamp, SKU, In, Date, Quantity, P.O. NUMBER, PARTY NAME).

Both are written through the PICKLIST sheet's own script (apps_script/PicklistApi.gs, action "kit"): the platform
never writes to Google directly, and only appends.

Rules:
  * Only a clean BOM can be made here: no line to fix in the Kitting sheet, written once, every child a real SKU.
  * Staff may take another make of a child (the user's answer: yes). The platform offers the other makes of the SAME
    part (the part number without its make ending: M20X60.TSB = M20X60.TSB.LJ) with their stock; any other SKU of
    the ITEM LIST may be typed too, and is marked "other make" in the history.
  * Not enough stock of a child (after the kits made since the last stock read) -> not saved.
  * The same request id twice = saved once (a lost answer can be retried safely).
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.utils import normalize_part_number

MAX_KITS = Decimal(10000)
NOT_WRITTEN = "is not in the Client list of column K"   # refused BEFORE writing: a changed retry is safe
OLD_SCRIPT = ("The PICKLIST sheet's script (PicklistApi.gs) must be updated before kits can be made or taken apart here. "
              "Nothing was saved. Paste the new PicklistApi.gs and deploy a New version (same link).")


class KitError(ValueError):
    pass


class RequestReused(KitError):
    """The same request id with DIFFERENT content: the page makes a new id."""


# ---------------------------------------------------------------- other makes of the same part
_SEG = re.compile(r"\.")
MIN_BASE_FOR_WORD = 8   # "6742014540" yes; "M24", "M20NUT" no
_WORD = re.compile(r"[A-Za-z]{3,}")


def part_base(part: str | None, make: str | None, description: str | None) -> str:
    """The part number without its make ending, normalised: "M20X60.TSB.LJ" (make LJ) -> "M20X60TSB";
    "6742-01-4540.Filter.Sure" (make Sure, a Filter) -> "6742014540". Sizes stay ("14X-32-11110.12MM")."""
    segs = [s for s in _SEG.split(str(part or "").strip()) if s.strip()]
    if not segs:
        return ""
    makes = {normalize_part_number(m) for m in re.split(r"[/,+&]", make or "")} | {normalize_part_number(make)}
    words = {w.upper() for w in _WORD.findall(description or "")}   # letters only: "510MM" is a size, never dropped
    while len(segs) > 1:
        last = segs[-1].strip()
        key = normalize_part_number(last)
        rest = normalize_part_number(".".join(segs[:-1])) or ""
        # a word of the description only goes when a real part number is left: "M24.Washer" (plain washer) must not
        # become "M24" (a spring washer is "M24" too), "M20-NUT.NYLOCK" not "M20-NUT"
        if key and (key in makes or (last.isalpha() and last.upper() in words and len(rest) >= MIN_BASE_FOR_WORD)):
            segs.pop()
        else:
            break
    return normalize_part_number(".".join(segs)) or ""


def _catalog(conn) -> tuple[dict[str, dict], dict[str, list[str]]]:
    rows = conn.execute("""SELECT DISTINCT ON (upper(sku)) upper(sku) AS sku, part_number, description,
                                  extra->>'MAKE' AS make, extra->>'LOCATION' AS location
                           FROM products WHERE is_active AND coalesce(sku, '') <> '' ORDER BY upper(sku), id DESC""").fetchall()
    by_sku, by_base = {}, {}
    for r in rows:
        b = part_base(r["part_number"], r["make"], r["description"])
        by_sku[r["sku"]] = {**r, "base": b}
        if b:
            by_base.setdefault(b, []).append(r["sku"])
    return by_sku, by_base


# ---------------------------------------------------------------- stock (the last read, less the kits made since)
def _since_stock_read(conn) -> dict[str, Decimal]:
    """Kits saved after the last stock read STARTED: what they changed (children -, parent +), not in the stock
    figures yet. (A margin here counted every kit twice until the next read: the platform reads the stock right
    after a save, so that read already has it.) Both times are this PC's clock (sent_at is written from Python)."""
    r = conn.execute("SELECT last_ok_at, ok_started_at FROM sync_status WHERE name = 'stock'").fetchone()
    if not r or not r["last_ok_at"]:
        return {}
    # sent_at is noted after the sheet's script answered (it flushes before answering): a read that started later has
    # the kit already. Not known when the read started (before migration 027): the end, less 5 minutes.
    started = r["ok_started_at"] or r["last_ok_at"] - timedelta(minutes=5)
    rows = conn.execute("SELECT kind, parent_sku, quantity, children FROM bom_kits WHERE status = 'sent' AND sent_at > %s",
                        (started,)).fetchall()
    change: dict[str, Decimal] = {}
    for k in rows:
        sign = Decimal(-1) if k["kind"] == "apart" else Decimal(1)   # taken apart: parent -, children +
        change[k["parent_sku"]] = change.get(k["parent_sku"], Decimal(0)) + sign * Decimal(k["quantity"])
        for c in k["children"]:
            change[c["sku"]] = change.get(c["sku"], Decimal(0)) - sign * Decimal(str(c["qty"]))
    return change


def _stock(conn, skus: list[str]) -> dict[str, Decimal | None]:
    from app.stock_sync import stock_for
    st = stock_for(conn, skus)
    change = _since_stock_read(conn)
    return {s: (None if st.get(s) is None else st[s] + change.get(s, Decimal(0))) for s in {x.upper() for x in skus}}


def _f(v: Decimal | None) -> float | int | None:
    if v is None:
        return None
    return int(v) if v == v.to_integral_value() else float(v)


# ---------------------------------------------------------------- the plan (what would go out / come in)
def plan(conn, parent_sku: str, kits: Decimal | int | None = None) -> dict[str, Any]:
    """The BOM of this parent for making kits: each child (the same child twice in the BOM = one row) with what one
    kit needs, what `kits` kits need, the stock, and the other makes of the same part. ok=False + why when this BOM
    can't be made from the platform."""
    from app import bom
    sku = str(parent_sku or "").strip().upper()
    p = next((x for x in bom.parents(conn) if x["sku"] and x["sku"] == sku), None)
    if p is None:
        conn.commit()
        raise KitError(f"{sku or 'This SKU'} is not a BOM parent (upload the Kitting sheet on the BOM page).")
    why = ""
    if p["blocks"] > 1:
        why = f"This BOM is written {p['blocks']} times in the Kitting sheet: keep only one there and upload it again."
    elif p["problems"]:
        why = f"{p['problems']} line(s) of this BOM must be fixed in the Kitting sheet first (see the red lines)."
    elif any(not c["sku"] or not c["qty"] or c["qty"] <= 0 for c in p["children"]):
        why = "A child item of this BOM has no SKU or no quantity in the Kitting sheet."
    by_sku, by_base = _catalog(conn)
    rows: dict[str, dict] = {}
    for c in p["children"]:
        if not c["sku"]:
            continue
        r = rows.get(c["sku"])
        if r is None:
            prod = by_sku.get(c["sku"], {})
            alts = [s for s in by_base.get(prod.get("base") or "", []) if s != c["sku"] and s != sku]
            r = rows[c["sku"]] = {"sku": c["sku"], "name": c["name"], "part_number": prod.get("part_number"),
                                  "make": prod.get("make"), "description": prod.get("description"),
                                  "location": prod.get("location"), "per_kit": Decimal(0), "alternatives": alts}
        r["per_kit"] += Decimal(str(c["qty"] or 0))
    skus = list(rows) + [a for r in rows.values() for a in r["alternatives"]] + [sku]
    stock = _stock(conn, skus)
    conn.commit()
    n = Decimal(kits) if kits is not None else None
    children = []
    for r in rows.values():
        need = r["per_kit"] * n if n is not None else None
        st = stock.get(r["sku"])
        children.append({**r, "per_kit": _f(r["per_kit"]), "need": _f(need), "stock": _f(st),
                         "short": None if need is None else _f(max(Decimal(0), need - (st or Decimal(0)))),
                         "alternatives": [{"sku": a, "part_number": by_sku[a]["part_number"], "make": by_sku[a]["make"],
                                           "description": by_sku[a]["description"], "stock": _f(stock.get(a))}
                                          for a in r["alternatives"]]})
    last = conn.execute("""SELECT created_at, children FROM bom_kits WHERE kind = 'make' AND status = 'sent'
                           AND parent_sku = %s ORDER BY created_at DESC LIMIT 1""", (sku,)).fetchone()
    last_made = None
    if last:   # the makes used in the last kit made from the platform (preselected when taking one apart)
        used = {c["bom_sku"]: c["sku"] for c in last["children"] if c.get("sku") and c["sku"] != c.get("bom_sku")}
        last_made = {"at": last["created_at"].astimezone().isoformat(), "other_makes": used}
    r = conn.execute("SELECT last_ok_at FROM sync_status WHERE name = 'stock'").fetchone()
    conn.commit()
    return {"last_made": last_made, "parent": {"sku": sku, "name": p["name"], "part_number": p["part_number"], "description": p["description"],
                       "make": p["make"], "stock": _f(stock.get(sku))},
            "ok": not why, "why": why, "kits": _f(n), "children": children,
            "stock_at": r["last_ok_at"].astimezone().isoformat() if r and r["last_ok_at"] else None}


# ---------------------------------------------------------------- saving
def _text(v: Any, n: int) -> str:
    return " ".join(str(v or "").split())[:n]


def _key(kind: str, parent: str, kits: Any, d: Any, party: str, po: str, children: list[dict]) -> tuple:
    def num(v):
        try:
            return Decimal(str(v))
        except (InvalidOperation, ValueError):
            return Decimal(-1)
    return (kind, parent.upper(), num(kits), str(d), party.upper(), po.upper(),
            tuple(sorted((str(c.get("sku") or "").upper(), num(c.get("qty"))) for c in children)))


def _out(r) -> dict[str, Any]:
    return {"id": r["id"], "kind": r["kind"], "created_at": r["created_at"].astimezone().isoformat(), "username": r["username"],
            "parent_sku": r["parent_sku"], "parent_name": r["parent_name"], "quantity": _f(Decimal(r["quantity"])),
            "kit_date": r["kit_date"].isoformat(), "party": r["party"], "po_number": r["po_number"],
            "children": r["children"], "status": r["status"], "out_first_row": r["out_first_row"],
            "out_rows": r["out_rows"], "in_row": r["in_row"], "warning": r["warning"], "error": r["error"]}


def check(conn, data: dict[str, Any], today: date | None = None, kind: str = "make") -> dict[str, Any]:
    """Everything the platform can check before the sheet: the kit to write, or KitError.
    kind "make": every child item needs the stock; "apart": the parent needs the stock (the children come back)."""
    today = today or date.today()
    what = "Kits to take apart" if kind == "apart" else "Kits to make"
    try:
        kits = Decimal(str(data.get("quantity")))
    except (InvalidOperation, ValueError):
        raise KitError(f"{what}: give a number.") from None
    if not kits.is_finite() or kits <= 0 or kits != kits.to_integral_value() or kits > MAX_KITS:
        raise KitError(f"{what} must be a whole number from 1 to {MAX_KITS}.")
    try:
        d = date.fromisoformat(str(data.get("date") or today.isoformat()))
    except ValueError:
        raise KitError("The date is not valid.") from None
    if d > today or d < today - timedelta(days=31):
        raise KitError("The date must be today or within the last month.")
    pl = plan(conn, str(data.get("parent_sku") or ""), kits)
    if not pl["ok"]:
        raise KitError(pl["why"])
    parent = pl["parent"]["sku"]
    chosen = {}
    for c in data.get("children") or []:
        b, s = str(c.get("bom_sku") or "").strip().upper(), str(c.get("sku") or "").strip().upper()
        if b:
            chosen[b] = s or b
    unknown = [b for b in chosen if b not in {c["sku"] for c in pl["children"]}]
    if unknown:
        raise KitError(f"{', '.join(unknown)} is not a child item of {parent}: reload the page.")
    by_sku, _ = _catalog(conn)
    conn.commit()
    out, need = [], {}
    for c in pl["children"]:
        use = chosen.get(c["sku"], c["sku"])
        if use == parent:
            raise KitError(f"{parent} can't be used as its own child item.")
        if use not in by_sku:
            raise KitError(f"{use} (instead of {c['sku']}) is not in the ITEM LIST.")
        qty = Decimal(str(c["per_kit"])) * kits
        out.append({"bom_sku": c["sku"], "sku": use, "per_kit": c["per_kit"], "qty": _f(qty),
                    "other_make": use != c["sku"], "same_part": use == c["sku"] or use in {a["sku"] for a in c["alternatives"]},
                    "make": by_sku[use]["make"], "part_number": by_sku[use]["part_number"]})
        need[use] = need.get(use, Decimal(0)) + qty
    if kind == "apart":   # only the parent goes out
        need = {parent: kits}
    stock = _stock(conn, list(need) + [c["sku"] for c in out])
    conn.commit()
    short = [f"{s} needs {_f(q)}, has {_f(stock.get(s)) if stock.get(s) is not None else 'no stock figure'}"
             for s, q in need.items() if stock.get(s) is None or stock[s] < q]
    if short:
        raise KitError("Not enough stock, nothing was saved: " + "; ".join(short) +
                       ". (Stock as last read from the IMS sheet, less the kits made since.)")
    for c in out:
        c["stock"] = _f(stock.get(c["sku"]))
    return {"parent_sku": parent, "parent_name": pl["parent"]["name"], "quantity": kits, "date": d,
            "party": _text(data.get("party"), 200),
            "po_number": "REVERSE BOM" if kind == "apart" else _text(data.get("po_number"), 100), "children": out}


def make(conn, sheet, data: dict[str, Any], username: str = "", today: date | None = None, kind: str = "make") -> dict[str, Any]:
    """Make kits (kind "make"): the child Out rows, then the parent In row. Take kits apart (kind "apart", the user's
    answers 2026-11-30): the parent Out, then the children back In, all in In/Out (Manual)1 with "REVERSE BOM".
    {"status": "ok", "kit"} / {"status": "client_not_in_list", "clients"} / check_only; KitError when refused."""
    if kind not in ("make", "apart"):
        raise KitError("Unknown kind.")
    button = "Take apart" if kind == "apart" else "Make kit"
    feature = "unkit" if kind == "apart" else "kit"
    from app.local_purchase_sheet import LocalPurchaseSheetError
    from app.picklist_save import _same_name, clear_options_cache, sheet_options
    from app.picklist_sheet import KitSheetNoAnswer
    today = today or date.today()
    try:
        rid = str(uuid.UUID(str(data.get("request_id"))))
    except ValueError:
        raise KitError("Missing request id: reload the page.") from None
    old = conn.execute("SELECT * FROM bom_kits WHERE request_id = %s", (rid,)).fetchone()
    conn.commit()
    mine = _key(kind, str(data.get("parent_sku") or ""), data.get("quantity"), data.get("date") or today.isoformat(),
                _text(data.get("party"), 200), "REVERSE BOM" if kind == "apart" else _text(data.get("po_number"), 100),
                [{"sku": c.get("sku") or c.get("bom_sku"), "qty": None} for c in data.get("children") or []])
    if old:
        theirs = _key(old["kind"], old["parent_sku"], old["quantity"], old["kit_date"].isoformat(), old["party"], old["po_number"],
                      [{"sku": c["sku"], "qty": None} for c in old["children"]])
        if old["status"] == "sent":
            if mine != theirs:
                raise RequestReused(f"This form was already used for {_f(Decimal(old['quantity']))} × {old['parent_sku']}. "
                                    f"Nothing was saved now. Press {button} again: it is saved as a new one.")
            return {"status": "ok", "kit": _out(old), "already": True}
        if mine != theirs and NOT_WRITTEN not in (old["error"] or "") and not (old["error"] or "").startswith("not written:"):
            raise RequestReused("The last try of this kit did not finish, and it was changed since. Nothing was saved now. "
                                f"Check In/Out (Manual)1 and In/Out (Form) first, then press {button} again.")
    k = check(conn, data, today, kind)
    opts = sheet_options(sheet)
    if feature not in (opts.get("features") or []):
        opts = sheet_options(sheet, refresh=True)
        if feature not in (opts.get("features") or []):
            raise KitError(OLD_SCRIPT)
    clients = opts.get("clients")
    if k["party"] and clients is not None:
        hit = next((c for c in clients if _same_name(c, k["party"])), None)
        if not hit:
            return {"status": "client_not_in_list", "client": k["party"], "clients": clients}
        k["party"] = hit
    sheet_kit = {"parent_sku": k["parent_sku"], "quantity": float(k["quantity"]), "date": k["date"].isoformat(),
                 "party": k["party"], "po_number": k["po_number"],
                 "children": [{"sku": c["sku"], "quantity": c["qty"]} for c in k["children"]]}
    if data.get("check_only"):
        return {**sheet.save_kit(rid, sheet_kit, check_only=True, apart=kind == "apart"), "check_only": True}
    fields = (kind, username[:60], k["parent_sku"], k["parent_name"][:300], k["quantity"], k["date"], k["party"], k["po_number"],
              json.dumps(k["children"]))
    with conn.transaction():
        if old:
            if old["status"] == "sending" and old["updated_at"] > datetime.now(old["updated_at"].tzinfo) - timedelta(minutes=3):
                raise KitError("This kit is being saved right now. Wait a moment, then reload.")
            conn.execute("""UPDATE bom_kits SET kind = %s, username = %s, parent_sku = %s, parent_name = %s, quantity = %s, kit_date = %s,
                            party = %s, po_number = %s, children = %s, status = 'sending', attempts = attempts + 1,
                            error = NULL, updated_at = now() WHERE id = %s""", (*fields, old["id"]))
            kid = old["id"]
        else:
            kid = conn.execute("""INSERT INTO bom_kits (kind, username, parent_sku, parent_name, quantity, kit_date, party,
                                  po_number, children, request_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                               (*fields, rid)).fetchone()["id"]

    def failed(msg: str) -> None:
        conn.rollback()
        conn.execute("UPDATE bom_kits SET status = 'failed', error = %s, updated_at = now() WHERE id = %s", (msg[:500], kid))
        conn.commit()
    try:
        ans = sheet.save_kit(rid, sheet_kit, apart=kind == "apart")
    except KitSheetNoAnswer as exc:
        failed(str(exc))
        raise KitError(f"No clear answer from the sheet ({exc}). It may or may not be written: press {button} "
                       "again with nothing changed (it can't be saved twice).") from None
    except LocalPurchaseSheetError as exc:
        if "unknown action" in str(exc).lower():
            failed("not written: old script")
            clear_options_cache()
            raise KitError(OLD_SCRIPT) from None
        failed("not written: " + str(exc))   # the script checks everything first and empties what it wrote
        raise KitError(f"Not saved: {exc}") from None
    if ans.get("status") == "client_not_in_list":
        failed(f'"{k["party"]}" {NOT_WRITTEN}')
        clear_options_cache()
        return {"status": "client_not_in_list", "client": k["party"], "clients": [str(c) for c in ans.get("clients") or []]}
    conn.execute("""UPDATE bom_kits SET status = 'sent', out_first_row = %s, out_rows = %s, in_row = %s, warning = %s,
                    error = NULL, sent_at = %s, updated_at = now() WHERE id = %s""",
                 (ans.get("out_first_row"), ans.get("out_rows"), ans.get("in_row"), ans.get("warning"),
                  datetime.now().astimezone(), kid))
    conn.commit()
    row = conn.execute("SELECT * FROM bom_kits WHERE id = %s", (kid,)).fetchone()
    conn.commit()
    return {"status": "ok", "kit": _out(row)}


def parties(conn, sheet) -> dict[str, Any]:
    """Names for the Party box. Column K of In/Out (Manual)1 with a strict dropdown: only its names (strict=True).
    K takes any name ("Show a warning", the sheet today): the names already written in K (most used first), then the
    names of K's dropdown the platform learned earlier; a new name can still be typed.
    Never waits for Google (asking the script takes ~10 s): its last answer if the platform has one, else it is asked
    in the background for next time. Saving checks column K anyway (the platform, then the script)."""
    import threading
    import time

    from app.picklist_save import _opts_cache, known_k_list, sheet_options
    clients = None
    if sheet is not None:
        cached = _opts_cache.get("data")
        if cached is not None:
            clients = cached.get("clients")
        if cached is None or time.time() - _opts_cache.get("at", 0) > 300:
            def ask():
                try:
                    sheet_options(sheet, refresh=True)
                except Exception:   # not reachable now: the names in the platform still help
                    pass
            threading.Thread(target=ask, daemon=True).start()
    if clients:
        return {"names": clients, "strict": True}
    used = [r["p"] for r in conn.execute("""SELECT mode() WITHIN GROUP (ORDER BY trim(party)) AS p FROM stock_moves WHERE source = 'manual'
                                            AND coalesce(trim(party), '') <> '' GROUP BY upper(trim(party))
                                            ORDER BY count(*) DESC, 1 LIMIT 2000""").fetchall()]
    learned = known_k_list(conn) or []
    seen, names = set(), []
    for n in used + sorted(learned, key=str.upper):
        k = " ".join(n.split()).upper()
        if k and k not in seen:
            seen.add(k)
            names.append(" ".join(n.split()))
    conn.commit()
    return {"names": names, "strict": False}


def recent(conn, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM bom_kits ORDER BY created_at DESC LIMIT %s", (limit,)).fetchall()
    conn.commit()
    return [_out(r) for r in rows]
