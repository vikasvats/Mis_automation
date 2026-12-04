"""Live sync from AEE FINAL IMS V3.0 (read-only, through the public CSV export):

  * stock    - the IMS tab's "Closing Stock" per SKU, every STOCK_SYNC_MINUTES (default 5)
  * products - the ITEM LIST tab, every PRODUCT_SYNC_MINUTES (default 30), imported only when it changed

Both run in a background thread during SYNC_HOURS (default 9-20), and on demand ("Refresh now"). Nothing is
ever written to Google. Pulling is used because Google can't reach this office PC from the internet.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import threading
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import requests

from app.config import get_settings

log = logging.getLogger("stock_sync")

IMS_GID = os.getenv("IMS_SHEET_GID", "1105757494")      # the IMS tab
STOCK_SYNC_MINUTES = float(os.getenv("STOCK_SYNC_MINUTES", "5"))
PRODUCT_SYNC_MINUTES = float(os.getenv("PRODUCT_SYNC_MINUTES", "30"))
MOVES_SYNC_MINUTES = float(os.getenv("MOVES_SYNC_MINUTES", "10"))        # In/Out (Manual)1 + IMPORT IN
ORDERLOG_SYNC_MINUTES = float(os.getenv("ORDERLOG_SYNC_MINUTES", "15"))  # Order_Log
BOM_SYNC_MINUTES = float(os.getenv("BOM_SYNC_MINUTES", "30"))            # the BOM sheet (through BomApi.gs)
KEEP_RAW_IMPORT_RUNS = 3                                # raw copies of the item list kept for checking


def _sync_hours() -> tuple[int, int]:
    try:
        a, b = (int(x) for x in os.getenv("SYNC_HOURS", "9-20").split("-"))
        return a, b
    except ValueError:
        return 9, 20


def _status(conn, name: str, **fields) -> None:
    cols = ", ".join(fields)
    vals = ", ".join(f"%({k})s" for k in fields)
    upd = ", ".join(f"{k} = EXCLUDED.{k}" for k in fields)
    conn.execute(f"INSERT INTO sync_status (name, {cols}) VALUES (%(name)s, {vals}) "
                 f"ON CONFLICT (name) DO UPDATE SET {upd}", {"name": name, **fields})
    conn.commit()


# ---------- stock ----------
def fetch_ims_rows(timeout: float = 120) -> list[list[str]]:
    sid = get_settings().google_sheet_id
    if not sid:
        raise RuntimeError("GOOGLE_SHEET_ID is not set.")
    r = requests.get(f"https://docs.google.com/spreadsheets/d/{sid}/export",
                     params={"format": "csv", "gid": IMS_GID}, timeout=(10, timeout))
    if r.status_code != 200 or "csv" not in r.headers.get("content-type", ""):
        raise RuntimeError(f"Could not read the IMS tab (HTTP {r.status_code}).")
    r.encoding = "utf-8"
    return list(csv.reader(io.StringIO(r.text)))


def parse_stock(rows: list[list[str]]) -> dict[str, Decimal | None]:
    """{SKU: closing stock} from the IMS tab (header row with "SKU CODE" and "Closing Stock")."""
    if not rows:
        raise RuntimeError("The IMS tab is empty.")
    head = [h.strip().lower() for h in rows[0]]
    try:
        i_sku, i_cs = head.index("sku code"), head.index("closing stock")
    except ValueError:
        raise RuntimeError(f'The IMS tab has no "SKU CODE" / "Closing Stock" column (found: {rows[0][:14]}).') from None
    out: dict[str, Decimal | None] = {}
    for r in rows[1:]:
        if len(r) <= max(i_sku, i_cs):
            continue
        sku = r[i_sku].strip().upper()
        if not sku:
            continue
        v = r[i_cs].strip().replace(",", "")
        try:
            out.setdefault(sku, Decimal(v) if v else None)
        except InvalidOperation:
            out.setdefault(sku, None)
    if not out:
        raise RuntimeError("No SKUs found in the IMS tab.")
    return out


def sync_stock(conn, rows: list[list[str]] | None = None) -> dict[str, Any]:
    started = datetime.now().astimezone()   # what this read can contain: everything written before it started
    _status(conn, "stock", last_try_at=started)
    try:
        stock = parse_stock(rows if rows is not None else fetch_ims_rows())
        # A cut-off read from Google must never wipe most of the stock: far fewer SKUs than last time = refused.
        prev = conn.execute("SELECT rows FROM sync_status WHERE name = 'stock' AND last_ok_at IS NOT NULL").fetchone()
        if prev and prev["rows"] and prev["rows"] >= 100 and len(stock) < prev["rows"] * 0.9:
            raise RuntimeError(f"the IMS tab came back with only {len(stock):,} SKUs (last time {prev['rows']:,}); "
                               "it looks incomplete, the previous stock is kept")
    except Exception as exc:
        _status(conn, "stock", message=f"Not updated: {exc}")
        raise
    with conn.transaction():
        conn.execute("DELETE FROM product_stock")
        with conn.cursor() as cur, cur.copy("COPY product_stock (sku, closing_stock) FROM STDIN") as copy:
            for sku, cs in stock.items():
                copy.write_row((sku, cs))
    now = datetime.now().astimezone()
    _status(conn, "stock", last_ok_at=now, ok_started_at=started, rows=len(stock), message=f"{len(stock)} SKUs")
    return {"rows": len(stock), "synced_at": now.isoformat()}


def stock_for(conn, skus: list[str]) -> dict[str, Decimal | None]:
    keys = sorted({s.upper() for s in skus if s})
    if not keys:
        return {}
    rows = conn.execute("SELECT sku, closing_stock FROM product_stock WHERE sku = ANY(%s)", (keys,)).fetchall()
    return {r["sku"]: r["closing_stock"] for r in rows}


def attach_stock(conn, products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adds "stock" (closing stock, or None) to product rows that have a SKU. Never fails a search."""
    try:
        stock = stock_for(conn, [p.get("sku") or "" for p in products])
    except Exception:  # e.g. the stock table not created yet: searching must still work
        conn.rollback()
        return products
    for p in products:
        if p.get("sku"):
            v = stock.get(p["sku"].upper())
            p["stock"] = None if v is None else (int(v) if v == v.to_integral_value() else float(v))
    return products


# ---------- products (ITEM LIST) ----------
def sync_products(conn, force: bool = False) -> dict[str, Any]:
    """Import ITEM LIST only when it changed since the last read (or when forced)."""
    from app.sheet_import import fetch_sheet_rows, run_import  # local import avoids a circular import

    _status(conn, "products", last_try_at=datetime.now().astimezone())
    try:
        rows = fetch_sheet_rows()
        digest = hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()
        last = conn.execute("SELECT content_hash FROM sync_status WHERE name = 'products'").fetchone()
        if not force and last and last["content_hash"] == digest:
            _status(conn, "products", last_ok_at=datetime.now().astimezone(), message="No change in the item list")
            return {"changed": False}
        summary = run_import(conn, rows, source="auto_sync" if not force else "google_sheet")
    except Exception as exc:  # shown in the "item list" label, the products stay as they were
        conn.rollback()
        _status(conn, "products", message=f"Not imported: {exc}")
        raise
    prune_raw_import(conn)
    _status(conn, "products", last_ok_at=datetime.now().astimezone(), content_hash=digest, rows=len(rows) - 1,
            message=f"{summary['inserted']} new, {summary['updated']} updated, {summary['deactivated']} deactivated")
    return {"changed": True, **summary}


def prune_raw_import(conn) -> None:
    """Keep the raw copy of only the last few imports (each one is a full copy of 13,200 rows)."""
    conn.execute("""DELETE FROM raw_import WHERE run_id NOT IN
                    (SELECT id FROM import_runs ORDER BY id DESC LIMIT %s)""", (KEEP_RAW_IMPORT_RUNS,))
    conn.commit()


def status(conn) -> dict[str, Any]:
    rows = conn.execute("SELECT name, last_ok_at, last_try_at, rows, message FROM sync_status").fetchall()
    out: dict[str, Any] = {r["name"]: {k: (v.isoformat() if isinstance(v, datetime) else v)
                                       for k, v in r.items() if k != "name"} for r in rows}
    start, end = _sync_hours()
    out["hours"] = {"start": start, "end": end, "now_in_hours": start <= datetime.now().hour < end,
                    "auto": os.getenv("AUTO_SYNC", "on").lower() != "off"}
    return out


# ---------- background thread ----------
_started = False
_run_lock = threading.Lock()   # "Refresh now" and the timer never run at the same moment


def run_due(force: bool = False) -> dict[str, Any]:
    """Run what is due (or everything, when forced). Used by the timer and by "Refresh now"."""
    from app.db import connect

    done: dict[str, Any] = {}
    with _run_lock, connect() as conn:
        st = {r["name"]: r for r in conn.execute("SELECT name, last_ok_at FROM sync_status").fetchall()}

        def due(name: str, minutes: float) -> bool:
            last = st.get(name, {}).get("last_ok_at") if st.get(name) else None
            return force or last is None or (datetime.now().astimezone() - last).total_seconds() >= minutes * 60

        if due("stock", STOCK_SYNC_MINUTES):
            try:
                done["stock"] = sync_stock(conn)
            except Exception as exc:
                log.warning("stock sync failed: %s", exc)
                done["stock"] = {"error": str(exc)}
        if due("products", PRODUCT_SYNC_MINUTES):
            try:
                done["products"] = sync_products(conn, force=force)
            except Exception as exc:
                log.warning("product sync failed: %s", exc)
                done["products"] = {"error": str(exc)}
        # dashboard copies: In/Out (Manual)1 + IMPORT IN, and Order_Log (read-only)
        from app import dashboard
        if due("moves", MOVES_SYNC_MINUTES):
            try:
                done["moves"] = dashboard.sync_moves(conn)
            except Exception as exc:
                log.warning("in/out sync failed: %s", exc)
                done["moves"] = {"error": str(exc)}
            else:
                try:  # Local Purchase: items whose full quantity came In are marked bought (platform only)
                    from app.local_purchase import mark_received
                    done["moves"]["received"] = mark_received(conn)
                except Exception as exc:
                    conn.rollback()
                    log.warning("local purchase check failed: %s", exc)
                try:  # Reorder page: "Ordered" marks whose full quantity came In are closed (platform only)
                    from app.reorder import close_arrived
                    done["moves"]["reorder_received"] = close_arrived(conn)
                except Exception as exc:
                    conn.rollback()
                    log.warning("reorder check failed: %s", exc)
        if get_settings().bom_script_url and due("bom", BOM_SYNC_MINUTES):
            try:  # the BOM list (a BOM typed straight into the sheet shows here; saved ones become "in the sheet")
                from app import bom
                from app.bom_sheet import get_bom_sheet
                done["bom"] = bom.read_from_sheet(conn, get_bom_sheet())
            except Exception as exc:
                conn.rollback()
                log.warning("BOM sheet read failed: %s", exc)
                done["bom"] = {"error": str(exc)}
        if get_settings().order_script_url and due("orderlog", ORDERLOG_SYNC_MINUTES):
            try:
                done["orderlog"] = dashboard.sync_order_log(conn)
            except Exception as exc:
                log.warning("Order_Log sync failed: %s", exc)
                done["orderlog"] = {"error": str(exc)}
    return done


def sync_moves_now(min_age_seconds: float = 20) -> dict[str, Any]:
    """Local Purchase "Reload": read In/Out (Manual)1 + IMPORT IN from the sheet now (read-only), so a purchase typed
    straight into the sheet shows without waiting for the 10-minute timer. Read at most once per min_age_seconds
    (many people pressing Reload together = one read). {"rows"} or {"skipped": True}; "last_ok_at" in both."""
    from app import dashboard
    from app.db import connect

    with _run_lock, connect() as conn:
        r = conn.execute("SELECT last_ok_at FROM sync_status WHERE name = 'moves'").fetchone()
        last = r["last_ok_at"] if r else None
        if last is not None and (datetime.now().astimezone() - last).total_seconds() < min_age_seconds:
            return {"skipped": True, "last_ok_at": last.isoformat()}
        done = dashboard.sync_moves(conn)
        try:  # Local Purchase: items whose full quantity came In are marked bought (platform only)
            from app.local_purchase import mark_received
            done["received"] = mark_received(conn)
        except Exception as exc:
            conn.rollback()
            log.warning("local purchase check failed: %s", exc)
        r = conn.execute("SELECT last_ok_at FROM sync_status WHERE name = 'moves'").fetchone()
        done["last_ok_at"] = r["last_ok_at"].isoformat() if r and r["last_ok_at"] else None
        return done


def _loop() -> None:
    time.sleep(20)  # let the server start first
    while True:
        try:
            start, end = _sync_hours()
            if start <= datetime.now().hour < end:
                run_due()
        except Exception:
            log.exception("sync loop")
        time.sleep(60)


def start_background_sync() -> None:
    """Started once by the server (not in tests: AUTO_SYNC=off)."""
    global _started
    if _started or os.getenv("AUTO_SYNC", "on").lower() == "off":
        return
    _started = True
    threading.Thread(target=_loop, name="stock-sync", daemon=True).start()
    log.info("live sync started: stock every %s min, products every %s min, hours %s",
             STOCK_SYNC_MINUTES, PRODUCT_SYNC_MINUTES, "-".join(map(str, _sync_hours())))
