"""Save Picklist: the items going out now become "Out" rows in In/Out (Manual)1, through the PICKLIST sheet's own
script (apps_script/PicklistApi.gs), with the same columns as its SAVE PICKLIST button:
A Timestamp, B SKU, C Out, D Date, E Qty, J PO Number, K Client Name, N Unit Price.

The user's rules (2026-11-24):
  * Qty starts as the ordered (still to send) qty; management may change it.
  * More than the stock may still be saved (management buys it after): a warning, and the dashboard shows it.
  * Transport / city / manual transport are typed; the last ones used for the customer are suggested.
  * Remarks and Order Qty per item and a custom message are optional (for the WhatsApp message).
  * The LOG tab is not written (not usable); this table is the picklist history.
"""

from __future__ import annotations

import html
import json
import re
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.dashboard import DashboardError, _n, party_key

MAX_QTY = Decimal(100000)
RECENT_HOURS = 12   # the same item of the same order saved again within this time: asked first
_opts_cache: dict[str, Any] = {"at": 0.0, "data": None}
OLD_SCRIPT = ("The PICKLIST sheet's script (PicklistApi.gs) must be updated before the platform saves picklists: "
              "the old one could leave half-written rows when the sheet refuses the client name. Nothing was saved. "
              "Paste the new PicklistApi.gs and deploy a new version (same link), or use the sheet's own SAVE PICKLIST button.")


def sheet_options(sheet, refresh: bool = False) -> dict[str, Any]:
    """The script's options: CUSTOMER REQ. list, the client names column K of In/Out accepts (None = any), and
    k_checked (the script checks K before writing). Kept 5 minutes."""
    if refresh or _opts_cache["data"] is None or time.time() - _opts_cache["at"] > 300:
        try:
            _opts_cache.update(at=time.time(), data=sheet.options())
        except Exception:
            if _opts_cache["data"] is None:
                raise
    return dict(_opts_cache["data"])


_REFUSAL = re.compile(r"Please enter one of the following values:\s*(.+?)(?:\.\s*Nothing was lost.*)?$", re.S)
_SUFFIX = re.compile(r"^(ltd|ltd\.|inc\.?|llp|pvt\.? ?ltd\.?|co\.?)$", re.I)   # "Co., Ltd": a comma inside one name


def parse_refusal(message: str) -> list[str] | None:
    """The names out of Google's refusal ("... Please enter one of the following values: A, B, C."), or None."""
    m = _REFUSAL.search(html.unescape(str(message or "")))
    if not m:
        return None
    text = m.group(1).strip()
    if text.endswith("."):
        text = text[:-1]
    out: list[str] = []
    for piece in text.split(", "):
        piece = piece.strip()
        if out and _SUFFIX.match(piece):
            out[-1] = f"{out[-1]}, {piece}"
        elif piece:
            out.append(piece)
    return out if len(out) >= 5 else None


def learn_k_list(conn, items: list[str], source: str) -> None:
    conn.execute("""INSERT INTO sheet_dropdowns (name, items, source, updated_at) VALUES ('inout_k', %s, %s, now())
                    ON CONFLICT (name) DO UPDATE SET items = EXCLUDED.items, source = EXCLUDED.source, updated_at = now()""",
                 (json.dumps(items), source))
    conn.commit()


def known_k_list(conn) -> list[str] | None:
    """Column K's names as last learned (old script: the platform checks against this before saving)."""
    r = conn.execute("SELECT items FROM sheet_dropdowns WHERE name = 'inout_k'").fetchone()
    conn.commit()
    return list(r["items"]) if r else None


def _old_script_allowed() -> bool:
    """PICKLIST_ALLOW_OLD_SCRIPT=yes in .env: the user allows saving through the old script for now."""
    from app.config import get_settings
    return bool(getattr(get_settings(), "picklist_allow_old_script", False))


def customer_reqs(sheet, refresh: bool = False) -> list[str]:
    return list(sheet_options(sheet, refresh).get("customer_reqs") or ["REGULAR"])


def clear_options_cache() -> None:
    _opts_cache.update(at=0.0, data=None)


def _same_name(a: str, b: str) -> bool:
    return " ".join(str(a or "").split()).upper() == " ".join(str(b or "").split()).upper()


def client_for(conn, customer: str, clients: list[str] | None) -> dict[str, Any]:
    """The name to write in column K for this Order_Log customer. how: "same" (the list has it), "remembered"
    (chosen by the user before for this customer), "close" (a suggestion only: the user must confirm it), or
    None (nothing close: the user picks from the list)."""
    if clients is None:                                   # column K takes any name
        return {"name": customer, "how": "same"}
    hit = next((c for c in clients if _same_name(c, customer)), None)
    if hit:
        return {"name": hit, "how": "same"}
    ck = party_key(customer)
    for r in conn.execute("""SELECT customer, sheet_client FROM picklists WHERE status = 'sent' AND sheet_client IS NOT NULL
                             ORDER BY created_at DESC LIMIT 2000""").fetchall():
        if party_key(r["customer"]) == ck:
            rem = next((c for c in clients if _same_name(c, r["sheet_client"])), None)
            if rem:
                conn.commit()
                return {"name": rem, "how": "remembered"}
    conn.commit()
    close = [c for c in clients if party_key(c) == ck]
    if not close:
        from rapidfuzz import fuzz, process
        best = process.extractOne(" ".join(customer.upper().split()), [c.upper() for c in clients], scorer=fuzz.token_set_ratio)
        if best and best[1] >= 90:
            close = [clients[best[2]]]
    return {"name": close[0], "how": "close"} if close else {"name": None, "how": None}


def suggestions(conn, customer: str) -> dict[str, Any]:
    """What was used for this customer last time (transport, city, manual transport), and every transport / city
    used before (for the typing suggestions)."""
    rows = conn.execute("""SELECT customer, transport, city, manual_transport, created_at FROM picklists
                           WHERE status = 'sent' ORDER BY created_at DESC LIMIT 3000""").fetchall()
    conn.commit()
    ck = party_key(customer)
    last = next((r for r in rows if party_key(r["customer"]) == ck), None)
    def distinct(field):
        seen, out = set(), []
        for r in rows:
            v = (r[field] or "").strip()
            if v and v.upper() not in seen:
                seen.add(v.upper())
                out.append(v)
        return out[:200]
    return {"last": {"transport": last["transport"], "city": last["city"], "manual_transport": last["manual_transport"],
                     "date": last["created_at"].astimezone().date().isoformat()} if last else None,
            "transports": distinct("transport"), "cities": distinct("city"), "manual_transports": distinct("manual_transport")}


def for_order(conn, order_number: str) -> list[dict[str, Any]]:
    """Picklists already saved for this order (shown in the Picklist tab)."""
    rows = conn.execute("""SELECT * FROM picklists WHERE upper(order_number) = upper(%s) ORDER BY created_at DESC LIMIT 20""",
                        (order_number,)).fetchall()
    conn.commit()
    return [_out(r) for r in rows]


def _out(r) -> dict[str, Any]:
    return {"id": r["id"], "status": r["status"], "order_number": r["order_number"], "customer": r["customer"],
            "po_number": r["po_number"], "customer_req": r["customer_req"], "transport": r["transport"], "city": r["city"],
            "manual_transport": r["manual_transport"], "message": r["message"], "pick_date": r["pick_date"].isoformat(),
            "items": r["items"], "over_stock": r["over_stock"], "first_row": r["first_row"], "rows": r["rows"],
            "error": r["error"], "warning": r["warning"], "created_at": r["created_at"].astimezone().isoformat(),
            "sheet_client": r.get("sheet_client")}


def _text(v: Any, n: int) -> str:
    return " ".join(str(v or "").split())[:n]


def _check(conn, data: dict[str, Any], today: date) -> dict[str, Any]:
    from app.stock_sync import stock_for
    order_number = _text(data.get("order_number"), 60)
    lines = conn.execute("""SELECT * FROM order_log_lines WHERE upper(order_number) = upper(%s) ORDER BY sheet_row""",
                         (order_number,)).fetchall()
    if not lines:
        raise DashboardError(f"Order {order_number} is not in Order_Log.")
    first = lines[0]
    po = (first["po_number"] or "").strip() or (first["enquiry_number"] or "").strip()
    if not po:
        raise DashboardError(f"Order {first['order_number']} has no PO number (column J of In/Out needs it).")
    by_sku: dict[str, Any] = {}
    by_row: dict[int, Any] = {}
    for ln in lines:
        by_sku.setdefault(ln["sku"].upper(), ln)
        by_row[ln["sheet_row"]] = ln
    items = data.get("items") or []
    if not items:
        raise DashboardError("Tick at least one item to send.")
    if len(items) > 200:
        raise DashboardError("Too many items (max 200).")
    skus = [str(it.get("sku") or "").strip().upper() for it in items]
    stock = stock_for(conn, skus)
    prod = {r["sku"]: r for r in conn.execute(
        "SELECT upper(sku) AS sku, extra FROM products WHERE is_active AND upper(sku) = ANY(%s)", (skus,)).fetchall()}
    out, seen = [], set()
    for it, sku in zip(items, skus):
        # The page says which Order_Log row each item is ("row"): an order may have the same SKU on several rows
        # (different prices); each is then its own Out row at its own price. Without "row": the first row of the SKU.
        row = it.get("row")
        ln = by_row.get(row) if isinstance(row, int) else by_sku.get(sku)
        if ln is None or ln["sku"].upper() != sku:
            raise DashboardError(f"{sku or 'An item'} is not in order {first['order_number']}.")
        from app.dashboard import is_cancelled
        if is_cancelled(ln):
            raise DashboardError(f"{sku} was cancelled in order {first['order_number']} ({ln['status']}): it is not sent.")
        if sku not in prod:
            raise DashboardError(f'{sku} is not in the ITEM LIST: In/Out needs a real SKU. Correct the SKU of this item in '
                                 f'Order_Log (order {first["order_number"]}) first.')
        if ln["sheet_row"] in seen:
            raise DashboardError(f"{sku} is ticked twice for the same order row.")
        seen.add(ln["sheet_row"])
        try:
            qty = Decimal(str(it.get("qty")))
        except Exception:
            raise DashboardError(f"{sku}: the quantity is not a number.") from None
        if not (0 < qty <= MAX_QTY):
            raise DashboardError(f"{sku}: the quantity must be more than 0.")
        oq = it.get("order_qty")
        if oq not in (None, ""):
            try:
                oq = Decimal(str(oq))
            except Exception:
                raise DashboardError(f"{sku}: Order Qty is not a number.") from None
        else:
            oq = None
        st = stock.get(sku)
        out.append({"sku": ln["sku"], "qty": qty, "unit_price": ln["unit_price"],   # the price comes from that order row
                    "location": ((prod.get(sku) or {}).get("extra") or {}).get("LOCATION", ""),
                    "remark": _text(it.get("remark"), 200), "order_qty": oq,
                    "stock": st, "over": False})
    total: dict[str, Decimal] = {}
    for it in out:                       # over stock = all rows of a SKU together more than its stock
        total[it["sku"].upper()] = total.get(it["sku"].upper(), Decimal(0)) + it["qty"]
    for it in out:
        it["over"] = it["stock"] is None or total[it["sku"].upper()] > it["stock"]
    conn.commit()
    try:
        pick_date = date.fromisoformat(str(data.get("date") or today.isoformat()))
    except ValueError:
        raise DashboardError("The date is not valid.") from None
    if pick_date > today or pick_date < today - timedelta(days=31):
        raise DashboardError("The picklist date must be today or within the last month.")
    return {"order_number": first["order_number"], "customer": first["customer"], "po_number": po,
            "customer_req": _text(data.get("customer_req"), 60), "transport": _text(data.get("transport"), 120),
            "city": _text(data.get("city"), 80), "manual_transport": _text(data.get("manual_transport"), 120),
            "message": str(data.get("message") or "").strip()[:1000], "pick_date": pick_date, "items": out}


def _json_items(items: list[dict[str, Any]]) -> str:
    return json.dumps([{**it, "qty": str(it["qty"]), "unit_price": None if it["unit_price"] is None else str(it["unit_price"]),
                        "order_qty": None if it["order_qty"] is None else str(it["order_qty"]),
                        "stock": None if it["stock"] is None else str(_n(it["stock"]))} for it in items])


class RequestReused(DashboardError):
    """The same request id with DIFFERENT content: the page makes a new id (like Punch Order / Import / Local Purchase)."""


NOT_WRITTEN = "is not in the Client list of column K"   # the script refused BEFORE writing: a changed retry is safe


def _pick_key(client: Any, pick_date: Any, items: list[dict[str, Any]]) -> tuple:
    """What reaches the sheet: column K name, date, every (SKU, qty). Prices come from the order rows."""
    def num(v):
        try:
            return Decimal(str(v))
        except Exception:
            return Decimal(-1)
    return (" ".join(str(client or "").split()).upper(), str(pick_date or ""),
            tuple(sorted((str(it.get("sku") or "").strip().upper(), num(it.get("qty"))) for it in items)))


def _reused(old, data: dict[str, Any], today: date) -> bool:
    """True when this request id was used for a DIFFERENT picklist (another tab, or items changed after a failed
    save whose answer may have been lost: the script would answer with THAT save)."""
    old_items = old["items"] if isinstance(old["items"], list) else json.loads(old["items"] or "[]")
    mine = _pick_key(data.get("sheet_client") or old["sheet_client"], data.get("date") or today.isoformat(), data.get("items") or [])
    return mine != _pick_key(old["sheet_client"], old["pick_date"].isoformat(), old_items)


def save(conn, sheet, data: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    """Check the picklist and save it as Out rows. The same request_id twice = saved once.
    Answers {"status": "ok", ...}, {"status": "recent_save", "items": [...]} (asks first) or check_only."""
    today = today or date.today()
    try:
        rid = str(uuid.UUID(str(data.get("request_id"))))
    except ValueError:
        raise DashboardError("Missing request id: reload the page.") from None
    old = conn.execute("SELECT * FROM picklists WHERE request_id = %s", (rid,)).fetchone()
    conn.commit()
    if old and old["status"] == "sent":
        if _reused(old, data, today):
            raise RequestReused(f"This picklist form was already used to save {old['order_number']} (rows "
                                f"{old['first_row']}). Nothing was saved now. Press Save again: it is saved as a new picklist.")
        return {"status": "ok", "picklist": _out(old), "already": True}
    if old and not (old["status"] == "failed" and NOT_WRITTEN in (old["error"] or "")) and _reused(old, data, today):
        raise RequestReused("The last save of this picklist did not finish, and the items were changed since. Nothing was "
                            "saved now. Press Save again: it is saved as a new picklist (if the first one did reach the "
                            "sheet, you will be asked about the items saved a short while ago).")
    p = _check(conn, data, today)
    opts = sheet_options(sheet)
    if not opts.get("k_checked"):
        opts = sheet_options(sheet, refresh=True)        # updated a minute ago? ask the script again
        if not opts.get("k_checked") and not _old_script_allowed():
            raise DashboardError(OLD_SCRIPT)
    # column K only takes the names of its own dropdown: the name the user approved (or the same name)
    client = _text(data.get("sheet_client"), 200) or p["customer"]
    clients, learned = opts.get("clients"), False
    if clients is None and not opts.get("k_checked"):
        # the old script can't tell: check against the list learned from the sheet (its last refusal), unless the
        # user says the name was just added to the dropdown (force_client)
        clients, learned = known_k_list(conn), True
    if clients is not None and not (learned and data.get("force_client")):
        hit = next((c for c in clients if _same_name(c, client)), None)
        if not hit:
            return {"status": "client_not_in_list", "client": client, "clients": clients, "learned": learned,
                    "suggest": client_for(conn, p["customer"], clients)}
        client = hit
    # 2026-12-10: the page still showed the LAST order's client while the new one loaded, and 788 (GRN) was written
    # as PRA INDIA. A name that is not this order's client is written only when the page says the user confirmed it
    # (or it is the name the platform itself filled in: chosen before for this client / a close spelling approved).
    if party_key(client) != party_key(p["customer"]) and not data.get("client_confirmed"):
        raise DashboardError(f'Not saved: column K would say "{client}", but this order\'s client is "{p["customer"]}". '
                             "Reload the page (Ctrl+F5), check \"Client name in In/Out\" and save again.")
    p["sheet_client"] = client
    sheet_pick = {"client": client, "po_number": p["po_number"], "date": p["pick_date"].isoformat(),
                  "items": [{"sku": it["sku"], "quantity": float(it["qty"]),
                             "unit_price": None if it["unit_price"] is None else float(it["unit_price"])} for it in p["items"]]}
    if data.get("check_only"):
        return {**sheet.save_picklist(rid, sheet_pick, check_only=True), "check_only": True}
    if not data.get("confirm_recent"):
        # the same item of this order saved a short while ago (the Out rows may not be read back yet): ask first
        # A save that FAILED without a clear answer (timeout ...) may have reached the sheet too: asked as well.
        recent = conn.execute("""SELECT items, created_at, status FROM picklists WHERE upper(order_number) = upper(%s)
                                 AND created_at > now() - make_interval(hours => %s) AND request_id <> %s
                                 AND (status = 'sent' OR (status IN ('failed', 'sending') AND coalesce(error, '') NOT LIKE %s))""",
                              (p["order_number"], RECENT_HOURS, rid, f"%{NOT_WRITTEN}%")).fetchall()
        conn.commit()
        mine = {it["sku"].upper() for it in p["items"]}
        hits = [r for r in recent if any(i["sku"].upper() in mine for i in r["items"])]
        again = sorted({i["sku"] for r in hits for i in r["items"] if i["sku"].upper() in mine})
        if again:
            last = max(r["created_at"] for r in hits).astimezone()
            return {"status": "recent_save", "skus": again, "at": last.isoformat(),
                    "maybe": all(r["status"] != "sent" for r in hits)}   # only failed tries: they MAY be in In/Out
    over = any(it["over"] for it in p["items"])
    fields = (p["order_number"], p["customer"], p["po_number"], p["customer_req"], p["transport"], p["city"],
              p["manual_transport"], p["message"], p["pick_date"], _json_items(p["items"]), over, p["sheet_client"])
    with conn.transaction():
        if old:
            if old["status"] == "sending" and old["updated_at"] > datetime.now(old["updated_at"].tzinfo) - timedelta(minutes=3):
                raise DashboardError("This picklist is being saved right now. Wait a moment, then reload.")
            conn.execute("""UPDATE picklists SET order_number = %s, customer = %s, po_number = %s, customer_req = %s,
                            transport = %s, city = %s, manual_transport = %s, message = %s, pick_date = %s, items = %s,
                            over_stock = %s, sheet_client = %s, status = 'sending', attempts = attempts + 1, updated_at = now()
                            WHERE id = %s""",
                         (*fields, old["id"]))
            pid = old["id"]
        else:
            pid = conn.execute("""INSERT INTO picklists (order_number, customer, po_number, customer_req, transport, city,
                                  manual_transport, message, pick_date, items, over_stock, sheet_client, request_id, status, attempts)
                                  VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'sending', 1) RETURNING id""",
                               (*fields, rid)).fetchone()["id"]
    try:
        ans = sheet.save_picklist(rid, sheet_pick)
    except Exception as exc:
        conn.rollback()
        conn.execute("UPDATE picklists SET status = 'failed', error = %s, updated_at = now() WHERE id = %s", (str(exc)[:500], pid))
        conn.commit()
        refused = parse_refusal(str(exc))
        if refused:
            # the sheet refused the client name: its message lists every name it accepts. Kept, so the next save is
            # checked BEFORE writing. The OLD script may have written part of the rows: never "press Save again".
            learn_k_list(conn, refused, f"refusal at picklist {pid}")
            raise DashboardError(
                f'Not saved: the sheet refused the client name "{client}" (column K only takes the names of its dropdown). '
                f"The old PICKLIST script may have written PART of these rows in In/Out (Manual)1: check the last rows there "
                f"(SKU and qty without client / price) and complete them, or delete them, BEFORE saving again. "
                f"The platform has now learned column K's list: pick the right name in \"Client name in In/Out\".") from None
        raise DashboardError(f"Not saved: {exc}. Nothing was lost: press Save again (it can't be saved twice).") from None
    if ans.get("status") == "client_not_in_list":           # the list changed since it was read: nothing was written
        conn.execute("UPDATE picklists SET status = 'failed', error = %s, updated_at = now() WHERE id = %s",
                     (f'"{client}" is not in the Client list of column K', pid))
        conn.commit()
        clear_options_cache()
        clients = [str(c) for c in ans.get("clients") or []]
        return {"status": "client_not_in_list", "client": client, "clients": clients,
                "suggest": client_for(conn, p["customer"], clients)}
    conn.execute("""UPDATE picklists SET status = 'sent', first_row = %s, rows = %s, warning = %s, error = NULL,
                    sent_at = now(), updated_at = now() WHERE id = %s""",
                 (ans.get("first_row"), ans.get("rows"), ans.get("warning"), pid))
    conn.commit()
    row = conn.execute("SELECT * FROM picklists WHERE id = %s", (pid,)).fetchone()
    conn.commit()
    return {"status": "ok", "picklist": _out(row)}


def over_stock_alerts(conn, days: int = 60) -> list[dict[str, Any]]:
    """Dashboard: items saved in a picklist with more than the stock at that time (management buys them after).
    Shown until the stock is back to 0 or more."""
    from app.stock_sync import stock_for
    rows = conn.execute("""SELECT id, order_number, customer, items, created_at FROM picklists
                           WHERE status = 'sent' AND over_stock AND created_at > now() - make_interval(days => %s)
                           ORDER BY created_at DESC""", (days,)).fetchall()
    out = []
    for r in rows:
        for it in r["items"]:
            if it.get("over"):
                out.append({"picklist_id": r["id"], "order_number": r["order_number"], "customer": r["customer"],
                            "sku": it["sku"], "qty": _n(Decimal(it["qty"])),
                            "stock_then": None if it.get("stock") is None else _n(Decimal(it["stock"])),
                            "at": r["created_at"].astimezone().isoformat()})
    now = stock_for(conn, [a["sku"] for a in out])
    conn.commit()
    recent = datetime.now().astimezone() - timedelta(days=14)
    keep = []
    for a in out:
        a["stock_now"] = _n(now.get(a["sku"].upper()))
        a["short_now"] = a["stock_now"] is None or a["stock_now"] < 0      # IMS went below 0: still to buy
        if a["short_now"] or datetime.fromisoformat(a["at"]) > recent:
            keep.append(a)
    return keep
