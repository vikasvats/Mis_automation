"""Warehouses: made by an admin, with their staff (role "warehouse"), and what the staff picked (see migration 046).

  * An item belongs to the warehouse one of whose codes is in its location (the longest code wins); else to the
    default one (Office). Nothing is kept per picklist: change a code or a location and the item moves.
  * Marking as picked records the qty still to pick of that item (minus when something must be put back), so a qty
    raised after picking asks only for the extra. It never touches the stock or a Google Sheet.
  * Only picklists from the day this was switched on are asked for: the older ones were sent long ago.
"""

from __future__ import annotations

import re
import secrets
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.auth import AuthError
from app.dashboard import _n

from app.picklist_link import IST, _rows, link_path, place, warehouses

CODE = re.compile(r"^[A-Z0-9][A-Z0-9/.-]{1,9}$")


# --------------------------------------------------------------------------- admin
def _codes(conn, codes: Any, wid: int | None, default: bool) -> list[str]:
    if default:
        return []
    out = sorted({c for c in re.split(r"[,;\s]+", str(codes or "").upper()) if c})
    if not out:
        raise AuthError("Type at least one location code (e.g. RP), so the platform knows which items are there.")
    for c in out:
        if not CODE.match(c):
            raise AuthError(f'"{c}" is not a good location code: 2 to 10 letters or digits (e.g. RP).')
    for w in warehouses(conn, inactive=True):
        both = set(out) & set(w["codes"])
        if w["id"] != wid and w["is_active"] and both:
            raise AuthError(f'{", ".join(sorted(both))} is already the code of {w["name"]}.', 409)
    return out[:20]


def _name(conn, name: Any, wid: int | None) -> str:
    n = " ".join(str(name or "").split())[:60]
    if len(n) < 2:
        raise AuthError("Type the warehouse name.")
    if conn.execute("SELECT 1 FROM warehouses WHERE lower(name) = lower(%s) AND id IS DISTINCT FROM %s", (n, wid)).fetchone():
        raise AuthError(f'There is already a warehouse "{n}".', 409)
    return n


def listing(conn) -> list[dict[str, Any]]:
    """Every warehouse for the admin: its codes, staff, link and how many products are there."""
    whs = warehouses(conn, inactive=True)
    active = [w for w in whs if w["is_active"]]
    count: dict[int, int] = {}
    for r in conn.execute("SELECT extra->>'LOCATION' AS loc FROM products WHERE is_active").fetchall():
        w = place(r["loc"] or "", active)
        if w and (r["loc"] or "").strip():
            count[w["id"]] = count.get(w["id"], 0) + 1
    staff: dict[int, list[str]] = {}
    for r in conn.execute("""SELECT x.warehouse_id, u.full_name, u.username FROM user_warehouses x JOIN users u ON u.id = x.user_id
                             WHERE u.is_active AND u.role = 'warehouse' ORDER BY u.username""").fetchall():
        staff.setdefault(r["warehouse_id"], []).append(r["full_name"] or r["username"])
    conn.commit()
    return [{"id": w["id"], "name": w["name"], "codes": w["codes"], "is_default": w["is_default"], "active": w["is_active"],
             "path": link_path(w), "staff": staff.get(w["id"], []), "products": count.get(w["id"], 0)} for w in whs]


def add(conn, name: Any, codes: Any, by: str) -> None:
    n, c = _name(conn, name, None), _codes(conn, codes, None, False)
    conn.execute("INSERT INTO warehouses (name, codes, token, created_by) VALUES (%s, %s, %s, %s)",
                 (n, c, secrets.token_hex(16), by))
    conn.commit()


def _get(conn, wid: int) -> dict[str, Any]:
    w = conn.execute("SELECT * FROM warehouses WHERE id = %s", (wid,)).fetchone()
    if not w:
        raise AuthError("No such warehouse.", 404)
    return w


def change(conn, wid: int, name: Any = None, codes: Any = None, active: bool | None = None) -> None:
    w = _get(conn, wid)
    if active is False and w["is_default"]:
        raise AuthError(f'{w["name"]} gets every item with no other code: it can\'t be closed.')
    n = w["name"] if name is None else _name(conn, name, wid)
    c = w["codes"]
    if codes is not None or (active and not w["is_active"]):      # opened again: its codes may be another's by now
        c = _codes(conn, " ".join(w["codes"]) if codes is None else codes, wid, w["is_default"])
    conn.execute("UPDATE warehouses SET name = %s, codes = %s, is_active = coalesce(%s, is_active) WHERE id = %s", (n, c, active, wid))
    conn.commit()


def new_link(conn, wid: int) -> None:
    """A new address for its live link; the old one stops at once."""
    _get(conn, wid)
    conn.execute("UPDATE warehouses SET token = %s WHERE id = %s", (secrets.token_hex(16), wid))
    conn.commit()


def assign(conn, user_id: int, ids: list[int]) -> None:
    ok = {w["id"] for w in warehouses(conn)}
    if any(i not in ok for i in ids):
        raise AuthError("No such warehouse (reload the page).", 404)
    with conn.transaction():
        conn.execute("DELETE FROM user_warehouses WHERE user_id = %s", (user_id,))
        for i in sorted(set(ids)):
            conn.execute("INSERT INTO user_warehouses (user_id, warehouse_id) VALUES (%s, %s)", (user_id, i))
    conn.commit()


def assigned(conn) -> dict[int, list[int]]:
    """{user: its warehouses}"""
    out: dict[int, list[int]] = {}
    for r in conn.execute("SELECT * FROM user_warehouses ORDER BY warehouse_id").fetchall():
        out.setdefault(r["user_id"], []).append(r["warehouse_id"])
    return out


# --------------------------------------------------------------------------- the warehouse dashboard
def _mine(conn, user: dict[str, Any]) -> list[dict[str, Any]]:
    whs = warehouses(conn)
    if user["role"] == "admin":
        return whs
    ids = set(assigned(conn).get(user["id"], []))
    return [w for w in whs if w["id"] in ids]


def _events(conn, pids: list[int]) -> dict[tuple[int, str], list[dict[str, Any]]]:
    out: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for r in conn.execute("""SELECT * FROM warehouse_picks WHERE picklist_id = ANY(%s) AND undone_at IS NULL ORDER BY id""",
                          (pids,)).fetchall():
        out.setdefault((r["picklist_id"], r["sku"]), []).append(r)
    return out


def _may_undo(user: dict[str, Any], e: dict[str, Any], today: date) -> bool:
    return user["role"] == "admin" or (e["user_id"] == user["id"] and e["at"].astimezone(IST).date() == today)


def _last_press(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the newest press of "Mark as picked" saved. Only that can be undone: an older one under a newer one
    ("6 put back") would leave a picked qty that never was."""
    if not events:
        return []
    top = max(events, key=lambda e: e["id"])
    return [e for e in events if e["at"] == top["at"] and e["username"] == top["username"]]


def dashboard(conn, user: dict[str, Any]) -> dict[str, Any]:
    today = datetime.now(IST).date()
    whs = _mine(conn, user)
    ids = {w["id"] for w in whs}
    rows = [r for r in _rows(conn, None, today) if r["wid"] in ids and r["tracked"]]
    ev = _events(conn, sorted({r["pick"] for r in rows}))
    conn.commit()
    once: dict[tuple, dict[str, Any]] = {}       # the same SKU twice on a picklist (two prices): one row to pick
    for r in rows:
        k = (r["pick"], r["sku"].upper(), r["state"] == "gone")
        if k in once:
            once[k]["qty"] = _n(Decimal(str(once[k]["qty"])) + Decimal(str(r["qty"])))
        else:
            once[k] = r
    rows = list(once.values())
    per: dict[tuple[int, int], dict[int, dict[str, Any]]] = {}      # (picklist, warehouse) -> what was picked there
    for r in rows:
        per.setdefault((r["pick"], r["wid"]), {}).update({e["id"]: e for e in ev.get((r["pick"], r["sku"].upper()), [])})
    may = {e["id"] for es in per.values() for e in _last_press(list(es.values())) if _may_undo(user, e, today)}
    for r in rows:
        mine = ev.get((r["pick"], r["sku"].upper()), [])
        r["by"] = mine[-1]["username"] if mine else ""
        r["picked_at"] = mine[-1]["at"].astimezone(IST).isoformat() if mine else ""
        r["undo"] = any(e["id"] in may for e in mine)
    return {"user": user.get("full_name") or user["username"], "admin": user["role"] == "admin", "today": today.isoformat(),
            "warehouses": [{"id": w["id"], "name": w["name"]} for w in whs], "rows": rows}


def _lock(conn, pid: int, user: dict[str, Any], wid: int) -> list[dict[str, Any]]:
    """This picklist's rows in one of the user's warehouses; nobody else marks it until this is done."""
    if wid not in {w["id"] for w in _mine(conn, user)}:
        raise AuthError("This warehouse is not yours: ask the admin.", 403)
    conn.execute("SELECT pg_advisory_xact_lock(46, %s)", (pid,))
    rows = [r for r in _rows(conn, None, datetime.now(IST).date()) if r["pick"] == pid and r["wid"] == wid and r["tracked"]]
    if not rows:
        raise AuthError("This order is not here any more. The list was read again.", 409)
    return rows


def mark(conn, user: dict[str, Any], pid: int, wid: int, items: list[dict[str, Any]]) -> None:
    """items: [{sku, left}] as the page showed them: anything changed meanwhile, nothing is saved."""
    with conn.transaction():
        now = {r["sku"].upper(): r for r in _lock(conn, pid, user, wid) if r["left"]}
        seen: set[str] = set()
        for it in items:
            sku = str(it["sku"]).upper()
            r = now.get(sku)
            if r is None or sku in seen or Decimal(str(r["left"])) != Decimal(str(it["left"])):
                raise AuthError(f"Not saved: {sku} changed meanwhile. Check the quantity and press again.", 409)
            seen.add(sku)
            conn.execute("""INSERT INTO warehouse_picks (picklist_id, order_number, customer, sku, qty, user_id, username)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                         (pid, r["order"], r["client"], sku, Decimal(str(r["left"])), user["id"] or None, user["username"]))
    conn.commit()


def undo(conn, user: dict[str, Any], pid: int, wid: int) -> None:
    today = datetime.now(IST).date()
    with conn.transaction():
        skus = {r["sku"].upper() for r in _lock(conn, pid, user, wid)}
        done = [e for (_, sku), es in _events(conn, [pid]).items() if sku in skus for e in es]
        mine = [e for e in _last_press(done) if _may_undo(user, e, today)]
        if not mine:
            raise AuthError("Only the person who marked it can undo it, on the same day. Ask the admin.", 403)
        conn.execute("UPDATE warehouse_picks SET undone_at = now(), undone_by = %s WHERE id = ANY(%s)",
                     (user["username"], [e["id"] for e in mine]))
    conn.commit()


def pick_status(conn, pids: list[int]) -> dict[int, dict[str, Any]]:
    """For the office (Picklist page): {picklist: {items, done, by}} of the picklists the warehouses are asked for."""
    if not pids:
        return {}
    rows = [r for r in _rows(conn, None, datetime.now(IST).date()) if r["pick"] in pids and r["tracked"]]
    ev = _events(conn, pids)
    conn.commit()
    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        if r["state"] == "gone" and not r["left"]:
            continue
        o = out.setdefault(r["pick"], {"items": 0, "done": 0, "by": ""})
        o["items"] += 1
        o["done"] += r["left"] == 0
    for (pid, _), es in ev.items():
        if pid in out:
            names = [x for x in out[pid]["by"].split(", ") if x]
            out[pid]["by"] = ", ".join(dict.fromkeys([*names, *(e["username"] for e in es)]))
    return out


__all__ = ["listing", "add", "change", "new_link", "assign", "assigned", "dashboard", "mark", "undo", "pick_status"]
