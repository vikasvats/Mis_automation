"""FastAPI application."""

from __future__ import annotations

import csv
import io
import logging
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.db import DatabaseNotConfigured, connect
from app.extraction import MAX_UPLOAD_BYTES, ExtractionError, ai_available, extract_invoice, extract_text, reader_mode
from app import imports, orders
from app.import_sheet import ImportSheetError, get_import_sheet
from app.imports import ImportError_
from app.matching import match_part
from app.order_sheet import OrderSheet, OrderSheetError, get_order_sheet
from app.orders import OrderError, client_names
from app.search import bulk_search, search_products
from app.sheet_import import SheetFormatError, SheetNotConfigured, fetch_sheet_rows, run_import

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("api")

app = FastAPI(title="Quotation Platform API")

# Staff login: every page and action needs a login (app/auth_web.py); AUTH_REQUIRED=off only in automated tests.
from app import auth_web  # noqa: E402
auth_web.install(app)

# Answers over 1 KB are sent compressed (the order lists are ~10 times smaller): faster on mobile data and the VPS.
from fastapi.middleware.gzip import GZipMiddleware  # noqa: E402
app.add_middleware(GZipMiddleware, minimum_size=1000)


STATIC_DIR = Path(__file__).parent / "static"


@app.get("/", include_in_schema=False)
def search_page() -> FileResponse:
    # no-cache: the browser asks every time whether the page changed, so an update shows without Ctrl+F5.
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ---------- live sync from AEE FINAL IMS V3.0 (read-only): stock every 5 min, item list every 30 min ----------
@app.on_event("startup")
def _start_live_sync() -> None:
    from app.stock_sync import start_background_sync
    start_background_sync()


@app.get("/sync/status")
def sync_status() -> dict:
    """When stock and the item list were last read from the sheet (for the "as of" label)."""
    from app.stock_sync import status
    try:
        with connect() as conn:
            return status(conn)
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/sync/now")
def sync_now() -> dict:
    """"Refresh now": read the stock and the item list from the sheet right away (read-only)."""
    from app.stock_sync import run_due
    return run_due(force=True)


# ---------- dashboard (read-only copies of In/Out, IMPORT IN, Order_Log; only "don't deliver" is saved here) ----------
def _dashboard(days: int, cover_days: int, min_times: int) -> dict:
    from app.dashboard import overview
    try:
        with connect() as conn:
            return overview(conn, days=days, cover_days=cover_days, min_times=min_times)
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/dashboard")
async def dashboard(days: int = 90, cover_days: int = 30, min_times: int = 2) -> dict:
    """Invoice needed, stock running low (with suppliers), pending deliveries, data problems."""
    days, cover_days, min_times = max(7, min(days, 365)), max(1, min(cover_days, 365)), max(1, min(min_times, 50))
    return await run_in_threadpool(_dashboard, days, cover_days, min_times)


@app.get("/dashboard/suppliers")
def dashboard_suppliers(sku: str) -> dict:
    from app.dashboard import suppliers
    with connect() as conn:
        return {"sku": sku.upper(), "suppliers": suppliers(conn, [sku]).get(sku.strip().upper(), [])}


class ReorderMarkIn(BaseModel):
    sku: str = Field(min_length=1, max_length=40)
    qty: Decimal = Field(gt=0, le=1_000_000)
    kind: str = Field(pattern="^(local|import)$")
    supplier: str = Field(default="", max_length=200)
    expected_date: date | None = None
    note: str = Field(default="", max_length=300)


def _reorder_call(fn):
    from app.reorder import ReorderError
    try:
        with connect() as conn:
            return fn(conn)
    except ReorderError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/reorder")
async def reorder_api(days: int | None = None, cover_local: int | None = None, cover_import: int | None = None,
                      prep: int | None = None) -> dict:
    """Reorder page: what to buy for stock (local and imported apart), from sales, stock, open orders and on order."""
    from app.reorder import build
    return await run_in_threadpool(_reorder_call, lambda conn: build(
        conn, days=days, cover_local=cover_local, cover_import=cover_import, prep=prep))


@app.post("/reorder/ordered")
def reorder_mark(body: ReorderMarkIn, request: Request) -> dict:
    """"Ordered": this qty was ordered from a supplier; counted as on order until its In rows come (platform only)."""
    from app.reorder import mark_ordered
    return _reorder_call(lambda conn: mark_ordered(conn, body.model_dump(), _user_of(request)))


@app.post("/reorder/ordered/{mark_id}/{status}")
def reorder_mark_close(mark_id: int, status: str, request: Request) -> dict:
    """Close an "Ordered" mark by hand: received (came, entered another way) or cancelled (not ordered after all)."""
    from app.reorder import set_status
    return _reorder_call(lambda conn: set_status(conn, mark_id, status, _user_of(request)))


class DecisionIn(BaseModel):
    order_number: str = Field(min_length=1, max_length=60)
    skus: list[str] = Field(min_length=1, max_length=200)
    close: bool
    note: str = Field(default="", max_length=300)


@app.post("/dashboard/decision")
def dashboard_decision(body: DecisionIn) -> dict:
    """Management: the rest of these items won't be delivered (close), or open them again."""
    from app.dashboard import DashboardError, decide
    try:
        with connect() as conn:
            return {"changed": decide(conn, body.order_number.strip(), body.skus, body.close, body.note.strip())}
    except DashboardError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ---------- picklist (read-only: Order_Log items + live stock + location; nothing is written anywhere) ----------
@app.get("/picklist/orders")
def picklist_orders_api(q: str = "", limit: int = 60, state: str = "", include_cancelled: bool = False) -> dict:
    from app.dashboard import picklist_orders
    with connect() as conn:
        return {"orders": picklist_orders(conn, q.strip()[:80], max(1, min(limit, 300)),
                                          state if state in ("none", "part", "done", "cancelled") else "",
                                          include_cancelled=include_cancelled)}


def _picklist(order: str) -> dict:
    from app.dashboard import DashboardError, sync_order_log
    from app.dashboard import picklist as _picklist_of
    from app.warehouse import pick_status

    def picklist(conn, order: str) -> dict:
        res = _picklist_of(conn, order)
        done = pick_status(conn, [p["id"] for p in res["saved"] if p["status"] == "sent"])
        for p in res["saved"]:
            p["picked"] = done.get(p["id"])       # what the warehouses marked as picked
        return res
    with connect() as conn:
        try:
            return picklist(conn, order)
        except DashboardError as exc:
            # punched from here a few minutes ago: Order_Log is read every 15 minutes, so read it now once
            fresh = conn.execute("SELECT 1 FROM orders WHERE upper(order_number) = upper(%s) AND status = 'sent'",
                                 (order,)).fetchone()
            conn.commit()
            if not fresh:
                raise HTTPException(status_code=404, detail=str(exc))
            try:
                sync_order_log(conn)
                return picklist(conn, order)
            except DashboardError as exc2:
                raise HTTPException(status_code=404, detail=str(exc2))
            except Exception as exc2:  # Google not reachable
                raise HTTPException(status_code=503, detail=f"Order_Log could not be read now: {exc2}")


class PicklistItemIn(BaseModel):
    sku: str = Field(min_length=1, max_length=40)
    qty: float
    remark: str = Field(default="", max_length=200)
    order_qty: float | None = None
    row: int | None = None   # the Order_Log row of this item (the same SKU can be on several rows of an order)
    sent: float | None = None   # already sent, as the page shows it (older than the server's: look again first)


class PicklistMergeIn(BaseModel):
    row: int                 # Order_Log row
    inout_row: int           # the Out row of today whose qty goes up
    old: float
    new: float


class PicklistSaveIn(BaseModel):
    request_id: str = Field(min_length=30, max_length=40)
    order_number: str = Field(min_length=1, max_length=60)
    customer_req: str = Field(default="", max_length=60)
    transport: str = Field(default="", max_length=120)
    city: str = Field(default="", max_length=80)
    manual_transport: str = Field(default="", max_length=120)
    message: str = Field(default="", max_length=1000)
    date: str | None = None
    items: list[PicklistItemIn] = Field(min_length=1, max_length=200)
    confirm_recent: bool = False
    check_only: bool = False
    # the "Client name in In/Out" the user picked (column K only takes the names of its dropdown): without these two
    # fields the page's choice was dropped and the Order_Log name was always used
    sheet_client: str = Field(default="", max_length=200)
    force_client: bool = False
    # the user confirmed a column K name that is not the order's client (else the server refuses it)
    client_confirmed: bool = False
    # more of an item sent today: the existing Out rows that change (as /picklist/plan showed them)
    merge: list[PicklistMergeIn] = Field(default_factory=list, max_length=200)


@app.get("/picklist/options")
def picklist_options(customer: str = "", refresh: bool = False) -> dict:
    """CUSTOMER REQ. list (from the PICKLIST sheet) and the transport / city used for this customer before."""
    from app.picklist_save import client_for, sheet_options, suggestions
    with connect() as conn:
        out = suggestions(conn, customer.strip()[:200])
        try:
            from app.picklist_sheet import get_picklist_sheet
            opts = sheet_options(get_picklist_sheet(), refresh)
            out["customer_reqs"] = opts.get("customer_reqs") or ["REGULAR"]
            out["connected"], out["k_checked"], out["clients"] = True, opts.get("k_checked"), opts.get("clients")
            from app.picklist_save import _old_script_allowed, known_k_list
            out["old_script_allowed"] = not opts.get("k_checked") and _old_script_allowed()
            if out["clients"] is None and not opts.get("k_checked"):
                # old script: the list learned from the sheet (its refusal message), checked before saving
                out["clients"] = known_k_list(conn)
                out["clients_learned"] = out["clients"] is not None
            # the name for column K of In/Out: same / remembered / close (to confirm) / none (pick one)
            out["client"] = client_for(conn, customer.strip()[:200], out["clients"])
        except Exception as exc:  # not connected yet / Google not reachable: the form still works, saving won't
            out["customer_reqs"], out["connected"], out["sheet_error"] = ["REGULAR"], False, str(exc)
    out["wa_groups"] = _wa_groups()
    return out


def _wa_groups() -> dict:
    """Invite codes of the WhatsApp groups (from .env), for "open the group" on the WhatsApp buttons."""
    import re as _re
    from app.config import get_settings
    s = get_settings()
    codes = {}
    for kind, link in (("office", s.wa_office_group_link), ("godown", s.wa_godown_group_link)):
        m = _re.search(r"chat\.whatsapp\.com/(?:invite/)?([A-Za-z0-9]{10,40})", link or "")
        if m:
            codes[kind] = m.group(1)
    return codes


@app.post("/picklist/plan")
def picklist_plan(body: PicklistSaveIn) -> dict:
    """What Save Picklist would do: which items change an Out row of today (6 -> 10) and which get a new row. Read only."""
    from app.dashboard import DashboardError
    from app.picklist_merge import plan
    from app.sheet_edit import EditError
    try:
        with connect() as conn:
            return {"items": plan(conn, body.model_dump())}
    except EditError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"message": str(exc), **exc.extra} if exc.extra else str(exc))
    except DashboardError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/picklist/save")
def picklist_save(body: PicklistSaveIn, request: Request) -> dict:
    """Save Picklist: Out rows in In/Out (Manual)1 through the PICKLIST sheet's own script (more of an item sent today:
    its Out row's qty goes up instead, through the Local Purchase form's script)."""
    from app.dashboard import DashboardError
    from app.local_purchase_sheet import LocalPurchaseSheetError, LocalPurchaseSheetNotConfigured
    from app.picklist_merge import save
    from app.picklist_save import RequestReused
    from app.picklist_sheet import get_picklist_sheet
    from app.sheet_edit import EditError
    try:
        sheet = get_picklist_sheet()
    except LocalPurchaseSheetNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    try:
        with connect() as conn:
            res = save(conn, sheet, _lp_sheet, body.model_dump(), _user_of(request))
    except EditError as exc:
        if exc.extra.get("code") in ("changed", "no_answer"):
            _refresh_after_save()         # the sheet has something else than the platform's copy: read it again
        raise HTTPException(status_code=exc.status_code, detail={"message": str(exc), **exc.extra} if exc.extra else str(exc))
    except RequestReused as exc:   # the page makes a new request id
        raise HTTPException(status_code=409, detail={"message": str(exc), "code": "request_reused"})
    except DashboardError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except LocalPurchaseSheetError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if res.get("status") == "ok" and not res.get("check_only") and (not res.get("already") or "merged" in res):
        _refresh_after_save()
    return res


# ---------- The live picklist links (office / godown): see app/picklist_link.py ----------
PUBLIC_HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}


@app.get("/picklist/links")
def picklist_links() -> dict:
    """The warehouses and their live links."""
    from app.picklist_link import links
    with connect() as conn:
        from app.picklist_link import share_path
        return {"warehouses": links(conn), "all": share_path(conn)}


# ---------- The warehouse page (role warehouse + admins): see app/warehouse.py ----------
class PickedItemIn(BaseModel):
    sku: str = Field(min_length=1, max_length=40)
    left: float


class PickedIn(BaseModel):
    pick: int = Field(ge=1, le=2**31 - 1)
    warehouse: int = Field(ge=1, le=2**31 - 1)
    items: list[PickedItemIn] = Field(default_factory=list, max_length=300)


@app.get("/warehouse", include_in_schema=False)
def warehouse_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "warehouse.html", headers={"Cache-Control": "no-cache"})


def _warehouse(request: Request, do) -> dict:
    from app import warehouse
    from app.auth import AuthError
    user = _user_of(request) or {"id": 0, "username": "(no login)", "full_name": "", "role": "admin"}
    try:
        with connect() as conn:
            do(warehouse, conn, user)
            return warehouse.dashboard(conn, user)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@app.get("/warehouse/data")
def warehouse_data(request: Request) -> dict:
    return _warehouse(request, lambda w, conn, user: None)


@app.post("/warehouse/picked")
def warehouse_picked(body: PickedIn, request: Request) -> dict:
    if not body.items:
        raise HTTPException(status_code=422, detail="Nothing to mark.")
    return _warehouse(request, lambda w, conn, user: w.mark(conn, user, body.pick, body.warehouse, [i.model_dump() for i in body.items]))


@app.post("/warehouse/undo")
def warehouse_undo(body: PickedIn, request: Request) -> dict:
    return _warehouse(request, lambda w, conn, user: w.undo(conn, user, body.pick, body.warehouse))


@app.get("/live-picklist/{token}", include_in_schema=False)
def live_picklist_page(token: str) -> FileResponse:
    """No login. The page itself has no data; a wrong address is told so when it asks for the data."""
    return FileResponse(STATIC_DIR / "live-picklist.html", headers=PUBLIC_HEADERS)


@app.get("/live-picklist/{token}/data", include_in_schema=False)
def live_picklist_data(token: str, response: Response) -> dict:
    from app.picklist_link import IST, is_share, links, rows, warehouse_of
    response.headers.update(PUBLIC_HEADERS)
    with connect() as conn:
        if is_share(conn, token):          # the one link of every warehouse
            whs = [{k: w[k] for k in ("id", "name", "codes", "default")} for w in links(conn)]
            return {"name": "All orders", "all": True, "default": True, "warehouses": whs,
                    "today": datetime.now(IST).date().isoformat(), "rows": rows(conn, None)}
        w = warehouse_of(conn, token)
        if not w:
            raise HTTPException(status_code=404, detail="This link has stopped.", headers=PUBLIC_HEADERS)
        return {"name": w["name"], "all": False, "default": w["is_default"], "today": datetime.now(IST).date().isoformat(),
                "warehouses": [{"id": w["id"], "name": w["name"], "codes": w["codes"], "default": w["is_default"]}],
                "rows": rows(conn, w["id"])}


@app.get("/picklist")
async def picklist_api(order: str) -> dict:
    """One punched order: location, live stock, already sent, still to send, free for this order."""
    order = order.strip()
    if not order or len(order) > 60:
        raise HTTPException(status_code=422, detail="Give an order number.")
    return await run_in_threadpool(_picklist, order)


# ---------- Return Order + Replacement Order (Sales Order page): see app/returns.py ----------
class ReturnItemIn(BaseModel):
    sheet_row: int
    qty: float
    reason: str = Field(max_length=20)
    note: str = Field(default="", max_length=200)


class ReturnSaveIn(BaseModel):
    request_id: str = Field(min_length=30, max_length=40)
    order_number: str = Field(min_length=1, max_length=60)
    items: list[ReturnItemIn] = Field(min_length=1, max_length=100)
    transport: str = Field(default="", max_length=100)
    lr_no: str = Field(default="", max_length=60)
    note: str = Field(default="", max_length=300)


class ReturnReceiveIn(BaseModel):
    date: str | None = None
    party: str = Field(default="", max_length=200)


class ReturnCancelIn(BaseModel):
    note: str = Field(default="", max_length=200)


class ReplacementItemIn(BaseModel):
    sku: str = Field(min_length=1, max_length=40)
    was_sku: str = Field(default="", max_length=40)
    qty: float
    unit_price: float | None = None
    note: str = Field(default="", max_length=200)


class ReplacementSaveIn(BaseModel):
    request_id: str = Field(min_length=30, max_length=40)
    order_number: str = Field(min_length=1, max_length=60)
    return_id: int | None = None
    items: list[ReplacementItemIn] = Field(min_length=1, max_length=100)
    date: str | None = None
    note: str = Field(default="", max_length=300)
    sheet_client: str = Field(default="", max_length=200)


def _returns_call(fn):
    from app.local_purchase_sheet import LocalPurchaseSheetError, LocalPurchaseSheetNotConfigured
    from app.returns import ReturnError
    try:
        with connect() as conn:
            return fn(conn)
    except ReturnError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except LocalPurchaseSheetNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except LocalPurchaseSheetError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.get("/returns/order")
def returns_order(order: str) -> dict:
    """One punched order for a return / replacement: ordered, sent, already returned per item; its returns and replacements."""
    from app.returns import order_view
    return _returns_call(lambda conn: order_view(conn, order.strip()[:60]))


@app.get("/returns")
def returns_list(status: str = "", q: str = "", limit: int = 100) -> dict:
    from app.returns import list_returns
    return {"returns": _returns_call(lambda conn: list_returns(conn, status, q.strip()[:80], limit))}


@app.get("/returns/by-order")
def returns_by_order(orders: str = "") -> dict:
    """Per order (comma separated): returns, still in transit, replacements sent (for the Recent orders list)."""
    from app.returns import by_order
    return _returns_call(lambda conn: by_order(conn, [o.strip() for o in orders.split(",")[:300]]))


@app.post("/returns")
def returns_save(body: ReturnSaveIn, request: Request) -> dict:
    """Save a return: "in transit" on the platform; nothing is written to the sheets yet."""
    from app.returns import save_return
    return _returns_call(lambda conn: save_return(conn, body.model_dump(), _who(request)))


@app.post("/returns/{return_id}/receive")
def returns_receive(return_id: int, body: ReturnReceiveIn, request: Request) -> dict:
    """The goods came back: In rows (RETURN-<order>) in In/Out (Manual)1 through the Local Purchase form's script."""
    from app.local_purchase_sheet import get_local_purchase_sheet
    from app.returns import receive_return
    res = _returns_call(lambda conn: receive_return(conn, get_local_purchase_sheet(), return_id, body.model_dump(), _who(request)))
    if res.get("status") == "ok" and not res.get("already"):
        _refresh_after_save()
    return res


@app.post("/returns/{return_id}/cancel")
def returns_cancel(return_id: int, body: ReturnCancelIn, request: Request) -> dict:
    from app.returns import cancel_return
    return _returns_call(lambda conn: cancel_return(conn, return_id, body.note, _who(request)))


@app.get("/replacements")
def replacements_list(q: str = "", limit: int = 100) -> dict:
    from app.returns import list_replacements
    return {"replacements": _returns_call(lambda conn: list_replacements(conn, q.strip()[:80], limit))}


@app.post("/replacements")
def replacements_save(body: ReplacementSaveIn, request: Request) -> dict:
    """Send a replacement: Out rows (REPLACE-<order>) in In/Out (Manual)1 through the PICKLIST sheet's script."""
    from app.picklist_sheet import get_picklist_sheet
    from app.returns import save_replacement
    res = _returns_call(lambda conn: save_replacement(conn, get_picklist_sheet(), body.model_dump(), _who(request)))
    if res.get("status") == "ok" and not res.get("already"):
        _refresh_after_save()
    return res


# ---------- Costing (Quotation page): what was paid for each item, every year (read only; any staff) ----------
@app.get("/costing")
def costing_list(q: str = "", sort: str = "latest", kind: str = "", offset: int = 0, limit: int = 100) -> dict:
    """Every item with a purchase (imports and local purchases, all years): its latest rate, newest first."""
    from app import costing
    with connect() as conn:
        out = costing.search(conn, q.strip()[:120], sort, kind, offset, limit)
        if offset == 0:
            out["sources"] = costing.sources(conn)
        return out


@app.get("/costing/item")
def costing_item(key: str) -> dict:
    """One item's purchases, newest first."""
    from app import costing
    with connect() as conn:
        d = costing.history(conn, key.strip()[:120])
    if d["item"] is None:
        raise HTTPException(status_code=404, detail="No purchase of this item was found.")
    return d


# ---------- Accounts: "entered in Tally" for dispatches and local purchases (admin + accounts role) ----------
class TallyIn(BaseModel):
    kind: str = Field(max_length=10)
    key: str = Field(min_length=1, max_length=400)
    voucher: str = Field(default="", max_length=60)


def _who(request: Request) -> str:
    u = getattr(request.state, "user", None)
    return u["username"] if u else "(no login)"


def _accounts(fn, *args):
    from app.dashboard import DashboardError
    try:
        with connect() as conn:
            return fn(conn, *args)
    except DashboardError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/accounts/list")
async def accounts_list(kind: str = "sale", status: str = "todo", q: str = "") -> dict:
    """Dispatches (sale) or local purchases (purchase) from ACCOUNTS_START_DATE, with their Tally mark."""
    from app.accounts import entries
    return await run_in_threadpool(_accounts, entries, kind, status if status in ("todo", "done", "all") else "todo", q[:100])


@app.post("/accounts/mark")
def accounts_mark(body: TallyIn, request: Request) -> dict:
    from app.accounts import mark
    return _accounts(mark, body.kind, body.key, body.voucher, _who(request))


@app.post("/accounts/undo")
def accounts_undo(body: TallyIn) -> dict:
    from app.accounts import undo
    return _accounts(undo, body.kind, body.key)


# ---------- edits from the platform (Order_Log orders, NEED INVOICE purchases), through the sheets' own scripts ----------
class OrderEditLineIn(BaseModel):
    row: int
    sku: str | None = Field(default=None, max_length=40)
    part_number: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=300)
    make: str | None = Field(default=None, max_length=80)
    qty: float | None = None
    unit_price: float | None = None
    cancel: bool | None = None
    cancel_reason: str = Field(default="", max_length=30)     # one of sheet_edit.CANCEL_REASONS
    cancel_note: str = Field(default="", max_length=150)


class OrderCancelIn(BaseModel):
    reason: str = Field(max_length=30)
    note: str = Field(default="", max_length=150)


class OrderAddIn(BaseModel):
    sku: str = Field(min_length=1, max_length=40)
    qty: float
    unit_price: float | None = None
    part_number: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=300)
    make: str | None = Field(default=None, max_length=80)


class OrderEditIn(BaseModel):
    order_number: str = Field(min_length=1, max_length=60)
    request_id: str = Field(min_length=36, max_length=36)
    customer: str | None = Field(default=None, max_length=200)
    po_number: str | None = Field(default=None, max_length=80)
    lines: list[OrderEditLineIn] = Field(default_factory=list, max_length=300)
    add: list[OrderAddIn] = Field(default_factory=list, max_length=200)
    note: str = Field(default="", max_length=300)          # why (required when a rate goes down or an SKU changes)
    cancel_order: OrderCancelIn | None = None              # cancel the whole order (alone, nothing else in the Save)


class OrderDeleteIn(BaseModel):
    order_number: str = Field(min_length=1, max_length=60)
    rows: list[int] = Field(default_factory=list, max_length=300)    # the Order_Log rows of the items (not with whole)
    whole: bool = False                                              # the whole order
    request_id: str | None = Field(default=None, min_length=36, max_length=36)   # Delete (not needed for the preview)
    reason: str = Field(default="", max_length=40)
    note: str = Field(default="", max_length=150)
    out_rows: list[int] = Field(default_factory=list, max_length=300)       # the In/Out rows ticked (they go)
    shown_out: list[int] | None = Field(default=None, max_length=300)      # every In/Out row the page showed
    confirm_rows: list[int] = Field(default_factory=list, max_length=300)   # the Order_Log rows the page showed


class InvoiceFillIn(BaseModel):
    request_id: str = Field(min_length=36, max_length=36)
    rows: list[int] = Field(min_length=1, max_length=300)
    invoice_no: str = Field(min_length=1, max_length=60)
    confirm_duplicate: bool = False


class PriceRowIn(BaseModel):
    row: int
    unit_price: float


class PriceFillIn(BaseModel):
    request_id: str = Field(min_length=36, max_length=36)
    prices: list[PriceRowIn] = Field(min_length=1, max_length=300)


class UndoIn(BaseModel):
    request_id: str = Field(min_length=36, max_length=36)


class PurchaseWasItem(BaseModel):
    row: int
    sku: str = Field(default="", max_length=40)
    qty: float | None = None
    unit_price: float | None = None


class PurchaseWas(BaseModel):
    party: str = Field(default="", max_length=200)
    invoice: str = Field(default="", max_length=60)
    date_text: str = Field(default="", max_length=40)
    items: list[PurchaseWasItem] = Field(default_factory=list, max_length=100)


class PurchasePreviewIn(BaseModel):
    rows: list[int] = Field(min_length=1, max_length=100)


class PurchaseEditItem(BaseModel):
    row: int
    sku: str = Field(min_length=1, max_length=40)
    qty: float
    unit_price: float | None = None


class PurchaseEditIn(BaseModel):
    request_id: str = Field(min_length=36, max_length=36)
    shown: list[int] = Field(min_length=1, max_length=100)
    was: PurchaseWas
    party: str = Field(min_length=1, max_length=200)
    invoice_no: str = Field(default="", max_length=60)   # blank only when it was blank
    date: str = Field(min_length=10, max_length=10)
    items: list[PurchaseEditItem] = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=150)
    confirm_duplicate: bool = False


class PurchaseDeleteIn(BaseModel):
    request_id: str = Field(min_length=36, max_length=36)
    shown: list[int] = Field(min_length=1, max_length=100)
    was: PurchaseWas
    rows: list[int] = Field(min_length=1, max_length=100)
    reason: str = Field(default="", max_length=40)
    note: str = Field(default="", max_length=150)


class DispatchWasItem(BaseModel):
    row: int
    sku: str = Field(default="", max_length=40)
    qty: float | None = None
    unit_price: float | None = None


class DispatchWas(BaseModel):
    client: str = Field(default="", max_length=200)
    po: str = Field(default="", max_length=80)
    invoice: str = Field(default="", max_length=60)
    date_text: str = Field(default="", max_length=40)
    items: list[DispatchWasItem] = Field(default_factory=list, max_length=200)


class DispatchPreviewIn(BaseModel):
    rows: list[int] = Field(min_length=1, max_length=200)


class DispatchEditIn(BaseModel):
    request_id: str = Field(min_length=36, max_length=36)
    shown: list[int] = Field(min_length=1, max_length=200)
    was: DispatchWas
    client: str = Field(min_length=1, max_length=200)
    po: str = Field(default="", max_length=80)            # blank only when it was blank
    invoice_no: str = Field(default="", max_length=60)
    date: str = Field(min_length=10, max_length=10)
    items: list[PurchaseEditItem] = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=150)


class DispatchDeleteIn(BaseModel):
    request_id: str = Field(min_length=36, max_length=36)
    shown: list[int] = Field(min_length=1, max_length=200)
    was: DispatchWas
    rows: list[int] = Field(min_length=1, max_length=200)
    reason: str = Field(default="", max_length=40)
    note: str = Field(default="", max_length=150)


def _edit_call(fn, refresh, on_changed=None):
    """Run an edit; EditError -> HTTP error (with its code). The sheet changed meanwhile -> read again right away, so
    the page shows the latest data; saved -> read again in the background (the copy is already updated)."""
    from app.sheet_edit import EditError
    try:
        with connect() as conn:
            result = fn(conn)
    except EditError as exc:
        if exc.extra.get("code") == "changed" and on_changed:
            try:
                with connect() as conn:
                    on_changed(conn)
            except Exception:   # Google not reachable: the timer reads it later
                pass
        raise HTTPException(status_code=exc.status_code,
                            detail={"message": str(exc), **exc.extra} if exc.extra else str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    refresh()
    return result


def _user_of(request: Request):
    return getattr(request.state, "user", None)


def _order_sheet_or_503():
    from app.order_sheet import OrderSheetNotConfigured, get_order_sheet
    try:
        return get_order_sheet()
    except OrderSheetNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


def _sync_order_log(conn) -> None:
    from app.dashboard import sync_order_log
    sync_order_log(conn)


def _sync_moves(conn) -> None:
    from app.dashboard import sync_moves
    sync_moves(conn)


@app.get("/orders/edit")
def order_edit_get(order: str, request: Request) -> dict:
    """One punched order as Order_Log has it, what this login may change, and who changed what."""
    from app.sheet_edit import EditError, order_for_edit
    try:
        with connect() as conn:
            return order_for_edit(conn, order.strip()[:60], _user_of(request))
    except EditError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@app.post("/orders/edit")
def order_edit_save(body: OrderEditIn, request: Request) -> dict:
    """Change a punched order in Order_Log (client, PO, items, cancel, add items). Staff: today / yesterday's orders;
    admin: any; SKU change: admin only. Every row is checked by the sheet's script before anything is written."""
    from app.sheet_edit import edit_order
    sheet = _order_sheet_or_503()
    data = body.model_dump()
    return _edit_call(lambda conn: edit_order(conn, sheet, body.order_number.strip(), data, _user_of(request)),
                      _refresh_order_log, _sync_order_log)


@app.post("/orders/delete/preview")
def order_delete_preview(body: OrderDeleteIn, request: Request) -> dict:
    """What Delete item / Delete whole order would remove: the Order_Log rows, the items' Out rows in In/Out and the
    stock that comes back; problems = why it can't (nothing is deleted then). Read only."""
    from app.order_delete import preview
    from app.sheet_edit import EditError
    try:
        with connect() as conn:
            return preview(conn, body.order_number.strip(), body.rows, body.whole, _user_of(request))
    except EditError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@app.post("/orders/delete")
def order_delete(body: OrderDeleteIn, request: Request) -> dict:
    """Delete items / the whole order (the user's decision of 2026-12-08): the Out rows in In/Out first, then the
    Order_Log rows, each checked by the sheet's script first. A copy of every row is kept; Edit history shows it."""
    from app.order_delete import delete
    from app.picklist_sheet import get_picklist_sheet
    if not body.request_id:
        raise HTTPException(status_code=422, detail="Missing request_id.")

    def pick_sheet():
        from app.local_purchase_sheet import LocalPurchaseSheetNotConfigured
        from app.sheet_edit import EditError
        try:
            return get_picklist_sheet()
        except LocalPurchaseSheetNotConfigured as exc:
            raise EditError(str(exc), 503) from None
    return _edit_call(lambda conn: delete(conn, _order_sheet_or_503, pick_sheet, body.model_dump(), _user_of(request)),
                      _refresh_after_save, lambda conn: (_sync_moves(conn), _sync_order_log(conn)))


@app.post("/edits/purchase-invoice")
def purchase_invoice_fill(body: InvoiceFillIn, request: Request) -> dict:
    """Type the supplier's invoice no. on a NEED INVOICE purchase (column J of its In rows)."""
    from app.sheet_edit import fill_invoice
    sheet = _lp_sheet()
    return _edit_call(lambda conn: fill_invoice(conn, sheet, body.model_dump(), _user_of(request)),
                      _refresh_after_save, _sync_moves)


@app.post("/edits/purchase-price")
def purchase_price_fill(body: PriceFillIn, request: Request) -> dict:
    """Type the price of purchase rows saved at ₹0 (column N of their In rows): the price was not known then."""
    from app.sheet_edit import fill_price
    sheet = _lp_sheet()
    return _edit_call(lambda conn: fill_price(conn, sheet, body.model_dump(), _user_of(request)),
                      _refresh_after_save, _sync_moves)


@app.post("/purchase/change/preview")
def purchase_change_preview(body: PurchasePreviewIn, request: Request) -> dict:
    """Edit / Delete purchase: the purchase as In/Out has it now (every row), the stock of its items, and whether it
    can be changed (not when marked entered in Tally). Read only."""
    from app.purchase_edit import preview
    from app.sheet_edit import EditError
    try:
        with connect() as conn:
            return preview(conn, body.rows, _user_of(request))
    except EditError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail={"message": str(exc), **exc.extra} if exc.extra else str(exc))


@app.post("/purchase/edit")
def purchase_edit(body: PurchaseEditIn, request: Request) -> dict:
    """Edit purchase (the user's decision of 2026-12-09): party, invoice no., date, and per item SKU / qty / price,
    written to In/Out (Manual)1 through the Local Purchase form's script, every row checked first."""
    from app.purchase_edit import edit
    sheet = _lp_sheet()
    return _edit_call(lambda conn: edit(conn, sheet, body.model_dump(), _user_of(request)), _refresh_after_save, _sync_moves)


@app.post("/purchase/delete")
def purchase_delete(body: PurchaseDeleteIn, request: Request) -> dict:
    """Delete items / the whole purchase (the user's decision of 2026-12-09): the In rows go from In/Out (Manual)1,
    each checked first; a copy of every row is kept and Edit history shows it."""
    from app.purchase_edit import delete
    sheet = _lp_sheet()
    return _edit_call(lambda conn: delete(conn, sheet, body.model_dump(), _user_of(request)), _refresh_after_save, _sync_moves)


@app.get("/dispatch/history")
def dispatch_history(q: str = "", days: int = 30) -> dict:
    """Dispatches in In/Out (Manual)1 (read-only copy): the Out rows to clients, one entry per client + PO + invoice
    no. + date (saved from the Picklist here or typed in the sheet). days=0: all."""
    from app.dispatch_edit import listing
    with connect() as conn:
        return {"dispatches": listing(conn, q.strip()[:100], min(days, 36500) if days > 0 else None)}


@app.post("/dispatch/change/preview")
def dispatch_change_preview(body: DispatchPreviewIn, request: Request) -> dict:
    """Edit / Delete dispatch: the dispatch as In/Out has it now (every row), the stock of its items, the orders it
    counts for, and whether it can be changed (not when marked entered in Tally). Read only."""
    from app.dispatch_edit import preview
    from app.sheet_edit import EditError
    try:
        with connect() as conn:
            return preview(conn, body.rows, _user_of(request))
    except EditError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail={"message": str(exc), **exc.extra} if exc.extra else str(exc))


def _k_clients():
    """Column K's client names (None = any name, or not known): asked only when a dispatch's client is changed."""
    from app.picklist_save import known_k_list, sheet_options
    from app.picklist_sheet import get_picklist_sheet
    try:
        opts = sheet_options(get_picklist_sheet())
    except Exception:   # not reachable: the sheet's own dropdown still refuses a wrong name (nothing is kept then)
        return None
    if opts.get("clients") is not None:
        return opts["clients"]
    with connect() as conn:
        return known_k_list(conn)


@app.post("/dispatch/edit")
def dispatch_edit_save(body: DispatchEditIn, request: Request) -> dict:
    """Edit dispatch (the user's decision of 2026-12-09): client, PO, invoice no., date, and per item SKU / qty / price,
    written to In/Out (Manual)1 through the Local Purchase form's script (its "edit"), every row checked first."""
    from app.dispatch_edit import edit
    sheet = _lp_sheet()
    return _edit_call(lambda conn: edit(conn, sheet, body.model_dump(), _user_of(request), clients=_k_clients),
                      _refresh_after_save, _sync_moves)


@app.post("/dispatch/delete")
def dispatch_delete(body: DispatchDeleteIn, request: Request) -> dict:
    """Delete items / the whole dispatch (the user's decision of 2026-12-09): the Out rows go from In/Out (Manual)1
    through the PICKLIST sheet's script, each checked first; a copy of every row is kept and Edit history shows it."""
    from app.dispatch_edit import delete
    from app.local_purchase_sheet import LocalPurchaseSheetNotConfigured
    from app.picklist_sheet import get_picklist_sheet
    try:
        sheet = get_picklist_sheet()
    except LocalPurchaseSheetNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return _edit_call(lambda conn: delete(conn, sheet, body.model_dump(), _user_of(request)), _refresh_after_save, _sync_moves)


@app.get("/edits")
def edits_history(q: str = "", tab: str = "", ref: str = "", limit: int = 300) -> dict:
    """Who changed what from the platform, the newest first."""
    from app.sheet_edit import history
    with connect() as conn:
        return {"edits": history(conn, q[:100], ref[:80], tab[:40], limit)}


@app.get("/edits/actions")
def edits_actions(q: str = "", kind: str = "", who: str = "", days: int = 0, ref: str = "", limit: int = 150) -> dict:
    """Edit history as actions: one card per Save, who (name, role, computer), what in words, where, the result."""
    from app.edit_story import actions
    with connect() as conn:
        return actions(conn, q[:100], kind[:20], who[:40], days if days > 0 else None, ref[:80], limit)


@app.post("/edits/undo")
def edits_undo(body: UndoIn, request: Request) -> dict:
    """Put back the old values of one Save (checked: a cell changed again since then is not touched)."""
    from app.sheet_edit import undo

    def done():
        _refresh_order_log()
        _refresh_after_save()
    return _edit_call(lambda conn: undo(conn, body.request_id, _user_of(request), _order_sheet_or_503, _lp_sheet),
                      done, lambda conn: (_sync_order_log(conn), _sync_moves(conn)))


def _shortages() -> dict:
    from app.dashboard import cached, shortages
    with connect() as conn:
        return cached(conn, "shortages", shortages)


def _orders_board() -> dict:
    from app.dashboard import cached, orders_board
    with connect() as conn:
        return cached(conn, "orders_board", orders_board)


@app.get("/orders/board")
async def orders_board_api() -> dict:
    """Orders Dashboard: one card per punched order (newest first) with its items still to send. Read-only."""
    return await run_in_threadpool(_orders_board)


@app.get("/shortages")
async def shortages_api() -> dict:
    """Shortages tab: every punched order with items the stock can't cover (newest first), read-only."""
    return await run_in_threadpool(_shortages)


# ---------- local purchase: the "to buy" list (saved here only; the sheets are never changed) ----------
class PurchaseItem(BaseModel):
    sku: str = Field(min_length=1, max_length=40)
    qty: float


class PurchaseIn(BaseModel):
    order_number: str = Field(min_length=1, max_length=60)
    items: list[PurchaseItem] = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=300)


class PurchaseStatusIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)
    status: str


class PurchaseQtyIn(BaseModel):
    qty: float


def _purchase(fn, *args):
    from app.dashboard import DashboardError
    try:
        with connect() as conn:
            return fn(conn, *args)
    except DashboardError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/purchase/requests")
def purchase_add(body: PurchaseIn) -> dict:
    """Picklist: these short items of an order go on the Local Purchase list."""
    from app.local_purchase import add_requests
    return _purchase(add_requests, body.order_number, [i.model_dump() for i in body.items], body.note.strip())


@app.get("/purchase/requests")
def purchase_list(status: str = "open") -> dict:
    from app.local_purchase import list_requests
    return {"items": _purchase(list_requests, status if status in ("open", "done", "all") else "open")}


@app.post("/purchase/requests/status")
def purchase_status(body: PurchaseStatusIn) -> dict:
    """Bought / remove (cancelled) / back on the list (open)."""
    from app.local_purchase import set_status
    return {"changed": _purchase(set_status, body.ids, body.status)}


class PurchaseEntryItem(BaseModel):
    sku: str = Field(min_length=1, max_length=40)
    qty: float
    unit_price: float | None = None
    request_ids: list[int] = Field(default_factory=list, max_length=50)


class PurchaseEntryIn(BaseModel):
    request_id: str = Field(min_length=30, max_length=40)
    party: str = Field(min_length=1, max_length=200)
    invoice_no: str = Field(min_length=1, max_length=80)
    invoice_date: str = Field(min_length=8, max_length=10)
    items: list[PurchaseEntryItem] = Field(min_length=1, max_length=100)
    confirm_duplicate: bool = False
    check_only: bool = False


def _lp_sheet():
    from app.local_purchase_sheet import LocalPurchaseSheetNotConfigured, get_local_purchase_sheet
    try:
        return get_local_purchase_sheet()
    except LocalPurchaseSheetNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/purchase/parties")
def purchase_parties(skus: str = "", refresh: bool = False) -> dict:
    """The Local Purchase Entry Form's party dropdown (without stock corrections / transfers), suppliers first."""
    from app.local_purchase import parties
    from app.local_purchase_sheet import LocalPurchaseSheetError
    sheet = _lp_sheet()
    try:
        with connect() as conn:
            return parties(sheet, conn, [s for s in skus.upper().split(",") if s][:100], refresh)
    except LocalPurchaseSheetError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


def _refresh_order_log() -> None:
    """Read Order_Log again in the background (read-only), right after an order is punched."""
    import threading

    def run():
        try:
            from app import dashboard
            from app.stock_sync import _run_lock
            with _run_lock, connect() as conn:
                dashboard.sync_order_log(conn)
        except Exception:  # the 15-minute timer will do it
            pass
    threading.Thread(target=run, daemon=True).start()


def _refresh_after_save() -> None:
    """Read In/Out and the stock again right away, so the platform shows the purchase without waiting 10 minutes."""
    import threading

    def run():
        try:
            from app.stock_sync import run_due
            run_due(force=True)
        except Exception:  # the timer will do it later
            pass
    threading.Thread(target=run, daemon=True).start()


@app.post("/purchase/entries")
def purchase_entry(body: PurchaseEntryIn) -> dict:
    """Save a local purchase to In/Out (Manual)1 through the Local Purchase Entry Form's own script."""
    from app.dashboard import DashboardError
    from app.local_purchase import RequestReused, save_entry
    from app.local_purchase_sheet import LocalPurchaseSheetError
    sheet = _lp_sheet()
    try:
        with connect() as conn:
            res = save_entry(conn, sheet, body.model_dump())
    except RequestReused as exc:   # the page makes a new request id (like Punch Order / Import)
        raise HTTPException(status_code=409, detail={"message": str(exc), "code": "request_reused"})
    except DashboardError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except LocalPurchaseSheetError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if res.get("status") == "ok" and not res.get("check_only") and not res.get("already"):
        _refresh_after_save()
    return res


@app.get("/purchase/history")
def purchase_history(q: str = "", days: int = 90) -> dict:
    """Local purchases in In/Out (Manual)1 (read-only copy), one entry per party + invoice + date. days=0: all."""
    from app.local_purchase import purchases
    with connect() as conn:
        return {"purchases": purchases(conn, q.strip()[:100], min(days, 36500) if days > 0 else None)}   # 100 years = all


@app.post("/purchase/reload")
def purchase_reload() -> dict:
    """Local Purchase "Reload": read In/Out (Manual)1 + IMPORT IN from the sheet now (read-only; at most every 20 s)."""
    from app.stock_sync import sync_moves_now
    try:
        return sync_moves_now()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not read In/Out from the sheet: {exc}")


@app.get("/bom")
def bom_list() -> dict:
    """BOM page: every BOM parent with its children (stock now, how many can be made) and the last upload."""
    from app import bom, bom_change
    with connect() as conn:
        from app.bom_sheet import configured
        return {"import": bom.last_import(conn), "parents": bom.parents(conn), "waiting": bom_change.waiting_by_parent(conn),
                "sheet_connected": configured()}


class BomChangeLineIn(BaseModel):
    sku: str = Field(max_length=60)
    qty: float | str
    unit: str = Field(default="", max_length=20)


class BomChangeIn(BaseModel):
    parent_sku: str = Field(max_length=60)
    lines: list[BomChangeLineIn] = Field(max_length=80)
    note: str = Field(default="", max_length=300)
    sheet_key: str = Field(default="", max_length=300)   # the sheet BOM it replaces when that one has no SKU


@app.get("/bom/changes")
def bom_changes() -> dict:
    """New / changed BOMs made here: waiting to be pasted into the BOM sheet (with the rows to paste), and the recent
    ones that are in the sheet or cancelled."""
    from app import bom_change
    with connect() as conn:
        return bom_change.listing(conn)


@app.post("/bom/changes")
def bom_change_save(body: BomChangeIn, request: Request) -> dict:
    """Staff: a new BOM or a change to one (no approval, the user's answer 2026-12-04). Make kit uses it once an
    uploaded sheet has it."""
    from app import bom_change
    user = _user_of(request)
    try:
        with connect() as conn:
            return bom_change.save(conn, body.model_dump(), (user or {}).get("username", ""))
    except bom_change.ChangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/bom/changes/{change_id}/write")
def bom_change_write(change_id: int, request: Request) -> dict:
    """Write a saved BOM into the BOM sheet through its script (the user's decision 2026-12-04, option a): a changed
    BOM's old rows cleared, its rows appended; every cell in the Edit history (Undo there)."""
    from app import bom_change
    from app.bom_sheet import BomSheetNotConfigured, get_bom_sheet
    user = _user_of(request)
    try:
        sheet = get_bom_sheet()
    except BomSheetNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    try:
        with connect() as conn:
            return bom_change.write_to_sheet(conn, sheet, change_id, (user or {}).get("username", ""))
    except bom_change.ChangeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/bom/read")
def bom_read(request: Request) -> dict:
    """Read the BOM sheet now through its script (instead of uploading it as Excel)."""
    from app import bom
    from app.bom_sheet import BomSheetError, BomSheetNotConfigured, get_bom_sheet
    user = _user_of(request)
    try:
        sheet = get_bom_sheet()
    except BomSheetNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    try:
        with connect() as conn:
            return bom.read_from_sheet(conn, sheet, (user or {}).get("username", ""), force=True)
    except BomSheetError as exc:
        raise HTTPException(status_code=502, detail=f"Could not read the BOM sheet: {exc}")
    except bom.BomError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/bom/changes/{change_id}/cancel")
def bom_change_cancel(change_id: int, request: Request) -> dict:
    from app import bom_change
    user = _user_of(request)
    try:
        with connect() as conn:
            return bom_change.cancel(conn, change_id, (user or {}).get("username", ""))
    except bom_change.ChangeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/bom/skus")
def bom_skus() -> dict:
    """The SKUs that are BOM parents (the "BOM" tag in Punch Order, Picklist, the order lists)."""
    from app import bom
    with connect() as conn:
        return {"skus": bom.parent_skus(conn)}


@app.get("/bom/products")
def bom_products(q: str = "", only: str = "all", limit: int = 100, offset: int = 0) -> dict:
    """The item list with each SKU's place in the BOMs (parent / child of ...). only = all | parents | children."""
    from app import bom
    with connect() as conn:
        return bom.products(conn, q[:100], only if only in ("all", "parents", "children") else "all",
                            max(1, min(limit, 500)), max(0, offset))


@app.post("/bom/import")
async def bom_import(request: Request, file: UploadFile = File(...)) -> dict:
    """Admin: upload the AEE BOM / Full Kitting sheet (.xlsx). Its Raw tab replaces the whole BOM list.
    The Google Sheet is not changed."""
    from app import bom
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"The file is bigger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    user = _user_of(request)

    def run() -> dict:
        with connect() as conn:
            return bom.import_xlsx(conn, data, (user or {}).get("username", ""), file.filename or "")
    try:
        return await run_in_threadpool(run)
    except bom.BomError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ---------- Make kit: child items Out in In/Out (Manual)1 ("BOM" in J), then the parent In in In/Out (Form) ----------
class KitChildIn(BaseModel):
    bom_sku: str = Field(max_length=60)
    sku: str = Field(default="", max_length=60)   # another make taken instead of bom_sku ("" = the BOM's own SKU)


class KitIn(BaseModel):
    request_id: str = Field(max_length=60)
    parent_sku: str = Field(max_length=60)
    quantity: float
    date: str | None = Field(default=None, max_length=20)
    party: str = Field(default="", max_length=200)
    po_number: str = Field(default="", max_length=100)
    children: list[KitChildIn] = Field(default_factory=list, max_length=60)
    check_only: bool = False
    kind: str = Field(default="make", pattern="^(make|apart)$")   # apart = Take kit apart (REVERSE BOM)


@app.get("/bom/kit/plan")
def bom_kit_plan(sku: str, qty: float | None = None) -> dict:
    """What making `qty` kits of this BOM parent takes: each child, its stock, and the other makes of the same part."""
    from app import bom_kit
    from decimal import Decimal
    if qty is not None and not (0 < qty <= float(bom_kit.MAX_KITS)):
        raise HTTPException(status_code=422, detail=f"Kits to make must be from 1 to {bom_kit.MAX_KITS}.")
    try:
        with connect() as conn:
            return bom_kit.plan(conn, sku[:60], Decimal(str(qty)) if qty is not None else None)
    except bom_kit.KitError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/bom/kit")
def bom_kit_make(body: KitIn, request: Request) -> dict:
    """Make kit, or take kits apart (kind apart): written through the PICKLIST sheet's own script (append only)."""
    from app import bom_kit
    from app.local_purchase_sheet import LocalPurchaseSheetError, LocalPurchaseSheetNotConfigured
    from app.picklist_sheet import get_picklist_sheet
    try:
        sheet = get_picklist_sheet()
    except LocalPurchaseSheetNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    user = _user_of(request)
    try:
        with connect() as conn:
            res = bom_kit.make(conn, sheet, body.model_dump(), (user or {}).get("username", ""), kind=body.kind)
    except bom_kit.RequestReused as exc:
        raise HTTPException(status_code=409, detail={"message": str(exc), "code": "request_reused"})
    except bom_kit.KitError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except LocalPurchaseSheetError as exc:   # the options could not be read: nothing was written
        raise HTTPException(status_code=502, detail=str(exc))
    if res.get("status") == "ok" and not res.get("check_only") and not res.get("already"):
        _refresh_after_save()
    return res


@app.get("/bom/kit/parties")
def bom_kit_parties() -> dict:
    """Names for the Make kit Party box (column K's list, or the names used in In/Out when K takes any name)."""
    from app import bom_kit
    from app.local_purchase_sheet import LocalPurchaseSheetNotConfigured
    from app.picklist_sheet import get_picklist_sheet
    try:
        sheet = get_picklist_sheet()
    except LocalPurchaseSheetNotConfigured:
        sheet = None
    with connect() as conn:
        return bom_kit.parties(conn, sheet)


# ---------- Quotation (SAMPLE): rate suggestions per SKU; nothing is saved yet ----------
class QuotePricesIn(BaseModel):
    party: str = Field(default="", max_length=200)
    skus: list[str] = Field(default_factory=list, max_length=300)


@app.post("/quotation/prices")
def quotation_prices(body: QuotePricesIn) -> dict:
    """For each SKU: last sold to this party, last sold to anyone (Order_Log), last purchase cost (In/Out, IMPORT IN),
    stock and location. Read-only."""
    from app import quotation
    with connect() as conn:
        return quotation.suggest(conn, body.party, [s[:60] for s in body.skus])


class QuoteLineIn(BaseModel):
    sku: str = Field(default="", max_length=60)        # "" = a "no SKU" line (not in our item list yet)
    client_part: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=300)   # as on the quotation; empty = the item list's (our SKU)
    qty: str | float = 1
    rate: str | float | None = None
    hsn: str = Field(default="", max_length=20)
    delivery: str = Field(default="", max_length=40)


class QuoteIn(BaseModel):
    request_id: str = Field(max_length=60)
    id: int | None = None                       # set = change this draft (its number stays)
    party: str = Field(max_length=200)
    city: str = Field(default="", max_length=80)
    quote_date: str | None = Field(default=None, max_length=20)
    valid_until: str | None = Field(default=None, max_length=20)
    ref: str = Field(default="", max_length=80)
    pay_terms: str = Field(default="", max_length=120)
    price_terms: str = Field(default="", max_length=120)
    freight_terms: str = Field(default="", max_length=120)
    disc_pct: str | float = 0
    gst_on: bool = True
    freight: str | float = 0
    source: str = Field(default="", max_length=120)
    lines: list[QuoteLineIn] = Field(default_factory=list, max_length=300)


def _quote_user(request: Request) -> dict | None:
    """The logged-in user; with AUTH_REQUIRED=off (tests, the gate lets everything through) an unnamed admin."""
    from app.config import get_settings
    u = _user_of(request)
    if not u and not get_settings().auth_required:
        return {"username": "", "role": "admin"}
    return u


def _quote_call(fn):
    from app import quotation
    try:
        with connect() as conn:
            return fn(conn)
    except quotation.QuoteError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail={"message": str(exc), "code": exc.code} if exc.code else str(exc))


@app.post("/quotations")
def quotation_save(body: QuoteIn, request: Request) -> dict:
    """Save a quotation (new: the next AEE/Q/<FY>/NNN is given now; with id: change a draft)."""
    from app import quotation
    return _quote_call(lambda conn: quotation.save(conn, body.model_dump(), _quote_user(request)))


@app.get("/quotations")
def quotation_register(q: str = "", status: str = "", days: int | None = None, limit: int = 200) -> dict:
    from app import quotation
    return _quote_call(lambda conn: quotation.register(conn, q[:80], status[:20], days, max(1, min(limit, 1000))))


class QuoteNoteIn(BaseModel):
    note: str = Field(default="", max_length=300)


class QuoteSentIn(BaseModel):
    via: str = Field(max_length=20)
    phone: str = Field(default="", max_length=40)
    email: str = Field(default="", max_length=120)


@app.post("/quotations/{qid}/submit")
def quotation_submit(qid: int, request: Request) -> dict:
    """Draft -> waiting for approval."""
    from app import quotation
    return _quote_call(lambda conn: quotation.submit(conn, qid, _quote_user(request)))


class QuoteApproveIn(BaseModel):
    note: str = Field(default="", max_length=300)
    to_price_list: bool = False            # the admin's tick: also save these rates to the client's price list


@app.post("/quotations/{qid}/approve")
def quotation_approve(qid: int, body: QuoteApproveIn, request: Request) -> dict:
    """Admin: approve (a line below cost needs a note)."""
    from app import quotation
    return _quote_call(lambda conn: quotation.approve(conn, qid, _quote_user(request), body.note, body.to_price_list))


@app.post("/quotations/{qid}/return")
def quotation_return(qid: int, body: QuoteNoteIn, request: Request) -> dict:
    """Admin: back to draft, with what to change."""
    from app import quotation
    return _quote_call(lambda conn: quotation.return_draft(conn, qid, _quote_user(request), body.note))


@app.post("/quotations/{qid}/sent")
def quotation_sent(qid: int, body: QuoteSentIn, request: Request) -> dict:
    """Approved -> sent to the client (WhatsApp / email / other)."""
    from app import quotation
    return _quote_call(lambda conn: quotation.mark_sent(conn, qid, _quote_user(request), body.via, body.phone, body.email))


class QuoteLostIn(BaseModel):
    reason: str = Field(max_length=60)
    note: str = Field(default="", max_length=300)
    rate: str | float | None = None


class QuoteOrderIn(BaseModel):
    order_number: str = Field(max_length=40)


@app.post("/quotations/{qid}/lost")
def quotation_lost(qid: int, body: QuoteLostIn, request: Request) -> dict:
    """The client did not order: why (and the rate they got elsewhere, if known)."""
    from app import quotation
    return _quote_call(lambda conn: quotation.mark_lost(conn, qid, _quote_user(request), body.reason, body.note, body.rate))


@app.post("/quotations/{qid}/won")
def quotation_won(qid: int, body: QuoteOrderIn, request: Request) -> dict:
    """Won by an order already punched (another way): link its order number."""
    from app import quotation
    return _quote_call(lambda conn: quotation.link_order(conn, qid, _quote_user(request), body.order_number))


@app.post("/quotations/{qid}/reopen")
def quotation_reopen(qid: int, body: QuoteNoteIn, request: Request) -> dict:
    """Admin: undo a Won / Lost marked by mistake."""
    from app import quotation
    return _quote_call(lambda conn: quotation.reopen(conn, qid, _quote_user(request), body.note))


@app.post("/quotations/{qid}/followup")
def quotation_followup(qid: int, body: QuoteNoteIn, request: Request) -> dict:
    """The client was asked about the quotation (the note: what they said)."""
    from app import quotation
    return _quote_call(lambda conn: quotation.follow_up(conn, qid, _quote_user(request), body.note))


@app.get("/quotation/followups")
def quotation_followups() -> dict:
    """Sent quotations to ask the client about (no result yet)."""
    from app import quotation
    return _quote_call(lambda conn: {**quotation.followups(conn), "reasons": list(quotation.LOST_REASONS)})


@app.get("/quotation/stats")
def quotation_stats(days: int | None = 90) -> dict:
    """Win rate and the stages of the quotations dated in the last `days` (0 = all)."""
    from app import quotation
    return _quote_call(lambda conn: quotation.stats(conn, days if days and days > 0 else None))


@app.get("/quotations/{qid}/pdf")
def quotation_pdf(qid: int):
    """The quotation as a PDF file (AEE layout). Not approved: marked DRAFT - NOT APPROVED."""
    from fastapi.responses import Response as _Resp

    from app import quotation

    def run(conn):
        data, name = quotation.pdf(conn, qid)
        return _Resp(content=data, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{name}"'})
    return _quote_call(run)


@app.get("/quotation/waiting")
def quotation_waiting() -> dict:
    """How many quotations wait for an admin's approval (the sidebar badge)."""
    from app import quotation
    return _quote_call(lambda conn: {"waiting": quotation.waiting_count(conn), "followups": quotation.followup_count(conn)})


@app.get("/quotations/{qid}")
def quotation_get(qid: int) -> dict:
    from app import quotation
    return _quote_call(lambda conn: quotation.get(conn, qid))


class QuoteClientPartsIn(BaseModel):
    party: str = Field(default="", max_length=200)
    parts: list[str] = Field(default_factory=list, max_length=500)


@app.post("/quotation/client-parts")
def quotation_client_parts(body: QuoteClientPartsIn) -> dict:
    """Read-only: our SKU for the client's own part numbers (remembered from saved quotations)."""
    from app import quotation
    return _quote_call(lambda conn: {"skus": quotation.client_part_skus(conn, body.party, [x[:80] for x in body.parts])})


# ---------------------------------------------------------------- AEE Agent: the part no. inside a pasted line, learning
class AeeExtractIn(BaseModel):
    party: str = Field(default="", max_length=200)
    lines: list[str] = Field(default_factory=list, max_length=500)


class AeePairIn(BaseModel):
    alias: str = Field(max_length=200)
    sku: str = Field(max_length=60)


class AeeLearnIn(BaseModel):
    party: str = Field(default="", max_length=200)
    pairs: list[AeePairIn] = Field(default_factory=list, max_length=500)


class AeeForgetIn(BaseModel):
    party_key: str = Field(default="", max_length=200)
    alias_norm: str = Field(max_length=200)
    sku: str = Field(max_length=60)


def _aee_call(fn):
    from app import aee_agent
    try:
        with connect() as conn:
            return fn(conn)
    except aee_agent.AeeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@app.post("/products/extract")
def aee_extract(body: AeeExtractIn) -> dict:
    """Read-only: the part no. inside each pasted line (item list, what this client wrote before, approved rules)."""
    from app import aee_agent
    return _aee_call(lambda conn: {"lines": aee_agent.extract(conn, body.party, [x[:300] for x in body.lines])})


@app.post("/aee/learn")
def aee_learn(body: AeeLearnIn, request: Request) -> dict:
    """The products people chose for what the client wrote (Send from Multiple search / a document)."""
    from app import aee_agent
    uname = str((_quote_user(request) or {}).get("username") or "")[:60]
    return _aee_call(lambda conn: aee_agent.learn(conn, body.party, [p.model_dump() for p in body.pairs], uname))


@app.get("/aee/learning")
def aee_learning(q: str = "") -> dict:
    from app import aee_agent
    return _aee_call(lambda conn: aee_agent.learning(conn, q[:80]))


@app.get("/aee/waiting")
def aee_waiting() -> dict:
    from app import aee_agent
    return _aee_call(lambda conn: {"waiting": aee_agent.waiting_count(conn)})


@app.post("/aee/rules/{rule_id}/approve")
def aee_approve(rule_id: int, request: Request) -> dict:
    """Admin: use this prefix / suffix rule from now on."""
    from app import aee_agent
    uname = str((_quote_user(request) or {}).get("username") or "")[:60]
    return _aee_call(lambda conn: aee_agent.decide(conn, rule_id, True, uname))


@app.post("/aee/rules/{rule_id}/reject")
def aee_reject(rule_id: int, request: Request) -> dict:
    """Admin: never use / offer this rule."""
    from app import aee_agent
    uname = str((_quote_user(request) or {}).get("username") or "")[:60]
    return _aee_call(lambda conn: aee_agent.decide(conn, rule_id, False, uname))


@app.post("/aee/aliases/forget")
def aee_forget(body: AeeForgetIn) -> dict:
    """Admin: forget a remembered text (it was wrong)."""
    from app import aee_agent
    return _aee_call(lambda conn: aee_agent.forget(conn, body.party_key, body.alias_norm, body.sku))


@app.post("/quotation/link-candidates")
def quotation_link_candidates(body: QuoteClientPartsIn) -> dict:
    """Read-only: products now in the item list for the client part numbers of "no SKU" lines."""
    from app import quotation
    return _quote_call(lambda conn: {"candidates": quotation.link_candidates(conn, body.party, [x[:80] for x in body.parts])})


class QuoteLinkItem(BaseModel):
    line_no: int = Field(ge=1, le=1000)
    sku: str = Field(max_length=60)


class QuoteLinkIn(BaseModel):
    links: list[QuoteLinkItem] = Field(default_factory=list, max_length=300)


@app.post("/quotations/{qid}/link")
def quotation_link(qid: int, body: QuoteLinkIn, request: Request) -> dict:
    """Our product for "no SKU" lines (one click): only SKU / our part no. / make are filled in."""
    from app import quotation
    return _quote_call(lambda conn: quotation.link_lines(conn, qid, _quote_user(request), [x.model_dump() for x in body.links]))


@app.get("/logo.png")
def logo_png() -> FileResponse:
    """The AEE logo (the quotation preview)."""
    return FileResponse(STATIC_DIR / "logo.png", media_type="image/png", headers={"Cache-Control": "max-age=86400"})


@app.get("/quotation/party")
def quotation_party(name: str = "", skus: str = "") -> dict:
    """What the platform remembers for this client: terms, city, their part no. for these SKUs (comma separated)."""
    from app import quotation
    return _quote_call(lambda conn: quotation.party_info(conn, name[:200], [s for s in skus.split(",") if s.strip()][:300]))


# ---------- the Sheets page: the platform's copies of the Google Sheets, view-only (+ what changed) ----------
def _sheets_args(request: Request) -> dict:
    qp = request.query_params
    return {"q": qp.get("q", "")[:100], "filters": {k[2:]: v[:100] for k, v in qp.items() if k.startswith("f_")},
            "sort": qp.get("sort", "")[:40], "direction": qp.get("dir", "")[:4],
            "kinds": [k for k in qp.get("kinds", "").split(",") if k in ("changed", "removed", "added")] or None}


@app.get("/sheets/counts")
def sheets_counts() -> dict:
    from app import sheets_view
    with connect() as conn:
        return sheets_view.counts(conn)


@app.get("/sheets/{tab}/export")
def sheets_export(tab: str, request: Request):
    """The rows of a tab as they are filtered on screen, as an Excel file."""
    from fastapi.responses import Response as _Resp

    from app import sheets_view
    try:
        with connect() as conn:
            data, name = sheets_view.export_xlsx(conn, tab, **_sheets_args(request))
    except sheets_view.SheetsError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return _Resp(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                 headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/sheets/{tab}")
def sheets_rows(tab: str, request: Request, limit: int = 300, offset: int = 0) -> dict:
    """Rows of one of the sheet copies (or the Changes), newest first; search, column filters (f_<column>=text), sort."""
    from app import sheets_view
    try:
        with connect() as conn:
            return sheets_view.rows(conn, tab, limit=limit, offset=offset, **_sheets_args(request))
    except sheets_view.SheetsError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ---------- price lists per client (quotations step 4) ----------
def _price_call(fn):
    from app import price_list
    try:
        with connect() as conn:
            return fn(conn)
    except price_list.PriceListError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/pricelists")
def pricelists(party: str = "", q: str = "") -> dict:
    """The clients with a price list; with party: its rates (and the latest changes)."""
    from app import price_list
    return _price_call(lambda conn: price_list.listing(conn, party[:200], q[:80]))


@app.post("/pricelists/preview")
async def pricelists_preview(party: str = Form(...), file: UploadFile = File(...)) -> dict:
    """Admin: read a client's price list (.xlsx / .csv) and match its rows to our items. Nothing is saved."""
    from app import price_list
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"The file is bigger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")

    def run() -> dict:
        rows = price_list.read_file(data, file.filename or "")
        return _price_call(lambda conn: {**price_list.preview(conn, party[:200], rows), "file": (file.filename or "")[:120]})
    try:
        return await run_in_threadpool(run)
    except price_list.PriceListError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


class PriceListRowIn(BaseModel):
    sku: str = Field(max_length=60)
    rate: str | float
    client_part: str = Field(default="", max_length=80)


class PriceSaveIn(BaseModel):
    party: str = Field(max_length=200)
    rows: list[PriceListRowIn] = Field(max_length=2000)
    valid_until: str | None = Field(default=None, max_length=20)
    source: str = Field(default="typed", max_length=120)


@app.post("/pricelists/save")
def pricelists_save(body: PriceSaveIn, request: Request) -> dict:
    """Admin: save these rates to the client's price list (after the preview, or a typed change)."""
    from app import price_list
    return _price_call(lambda conn: price_list.save(conn, body.party, [r.model_dump() for r in body.rows], _quote_user(request),
                                                    body.source, body.valid_until or None))


class PriceRemoveIn(BaseModel):
    party: str = Field(max_length=200)
    sku: str = Field(max_length=60)


@app.post("/pricelists/remove")
def pricelists_remove(body: PriceRemoveIn, request: Request) -> dict:
    """Admin: take one item off the client's price list (kept in the change log)."""
    from app import price_list
    return _price_call(lambda conn: price_list.remove(conn, body.party, body.sku, _quote_user(request)))


@app.get("/bom/kits")
def bom_kits(limit: int = 50) -> dict:
    """Kits made from the platform, the newest first."""
    from app import bom_kit
    with connect() as conn:
        return {"kits": bom_kit.recent(conn, max(1, min(limit, 300)))}


@app.get("/purchase/entries")
def purchase_entries() -> dict:
    from app.local_purchase import recent_entries
    with connect() as conn:
        return {"entries": recent_entries(conn)}


@app.post("/purchase/requests/{rid}/qty")
def purchase_qty(rid: int, body: PurchaseQtyIn) -> dict:
    from app.local_purchase import set_qty
    _purchase(set_qty, rid, body.qty)
    return {"ok": True}


def _import(rows, source: str) -> dict:
    try:
        with connect() as conn:
            return run_import(conn, rows, source=source)
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except SheetFormatError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/import")
def import_from_google_sheet() -> dict:
    """Read-only import from the configured Google Sheet."""
    try:
        rows = fetch_sheet_rows()
    except SheetNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        log.exception("Reading Google Sheet failed")
        raise HTTPException(status_code=502, detail=f"Could not read Google Sheet: {exc}")
    return _import(rows, "google_sheet")


@app.post("/import/csv")
async def import_from_csv(file: UploadFile = File(...)) -> dict:
    """Import from an uploaded CSV (same columns as the sheet). Useful before the sheet is connected."""
    try:
        text = (await file.read()).decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="CSV must be UTF-8 encoded.")
    rows = list(csv.reader(io.StringIO(text)))
    return await run_in_threadpool(_import, rows, f"csv:{file.filename}")  # never block other users


@app.get("/products/search")
def products_search(q: str, limit: int = 20) -> dict:
    """Search by part number, SKU code or description. Typo-tolerant; best results first."""
    limit = max(1, min(limit, 100))
    try:
        with connect() as conn:
            return search_products(conn, q, limit)
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


class BulkLine(BaseModel):
    query: str | None = None
    qty: str | None = None


class BulkSearchRequest(BaseModel):
    lines: list[BulkLine] = Field(..., examples=[[{"query": "113-TF-93047", "qty": "2"}, {"query": "AE2834"}]])


@app.post("/products/search/bulk")
def products_search_bulk(req: BulkSearchRequest) -> dict:
    """Search many part numbers / SKU codes at once. One result row per input line."""
    try:
        with connect() as conn:
            lines = bulk_search(conn, [line.model_dump() for line in req.lines])
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    summary = {s: sum(1 for x in lines if x["status"] == s) for s in ("found", "did_you_mean", "not_found")}
    return {"summary": summary, "lines": lines}


class StockRequest(BaseModel):
    skus: list[str] = Field(default_factory=list, max_length=5000, examples=[["AE12151", "AE7739"]])


@app.post("/products/stock")
def products_stock(req: StockRequest) -> dict:
    """The closing stock now (the platform's copy of the IMS tab, read every few minutes) of SKUs a page already
    shows, so rows searched earlier don't keep an old stock. Read-only. null = not in the IMS tab / blank there."""
    from app.stock_sync import stock_for

    skus = sorted({s.strip().upper() for s in req.skus if s and s.strip()})
    try:
        with connect() as conn:
            found = stock_for(conn, skus)
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    out: dict[str, int | float | None] = {}
    for s in skus:
        v = found.get(s)
        out[s] = None if v is None else (int(v) if v == v.to_integral_value() else float(v))
    return {"stock": out}


@app.post("/invoices/extract")
async def invoices_extract(file: UploadFile = File(...), reader: str | None = Form(None)) -> dict:
    """Upload an invoice (PDF or image). It reads company, invoice number and the lines (part number,
    qty, rate); each line is matched to a product. Nothing is saved. `reader` (optional): free, both,
    gemini or claude; default INVOICE_READER in .env."""
    data = await file.read(MAX_UPLOAD_BYTES + 1)  # never more than the limit in memory (bigger = refused below)

    def work():
        with connect() as conn:
            return extract_invoice(conn, data, file.filename, file.content_type, reader=reader)
    try:
        # Reading a document (PDF, search, maybe Gemini for a minute) runs in a worker thread: done here
        # directly, it froze the whole server, every page and every user, until it finished.
        return await run_in_threadpool(work)
    except ExtractionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/invoices/readers")
def invoices_readers() -> dict:
    """For the reader setting on the Upload document tab: the default from .env (INVOICE_READER) and
    whether Gemini can be used (its key is in .env). Nothing secret is returned."""
    try:
        default = {"local": "free", "auto": "both"}.get(reader_mode(), reader_mode())
    except ExtractionError:
        default = "free"
    return {"default": default, "gemini_ready": ai_available("gemini")}


class TextExtractRequest(BaseModel):
    text: str = Field(..., examples=["Dear sir, please find our rates: 5D9344 seal 10 pcs @ 2.36 USD"])
    reader: str | None = Field(None, description="free, both, gemini or claude; default INVOICE_READER in .env")


@app.post("/documents/extract-text")
def documents_extract_text(req: TextExtractRequest) -> dict:
    """Read items typed in an email body (part number, qty, rate) with the AI reader; each line is
    matched to a product. Used by the Supplier Hub. Nothing is saved."""
    try:
        with connect() as conn:
            return extract_text(conn, req.text, reader=req.reader)
    except ExtractionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


class PartItem(BaseModel):
    description: str
    quantity: float | None = None


class PartSuggestRequest(BaseModel):
    items: list[PartItem]
    context: str = ""


class PartApproveRequest(BaseModel):
    description: str
    part_number: str
    brand: str | None = None
    source_url: str | None = None


@app.post("/parts/suggest")
def parts_suggest(req: PartSuggestRequest) -> dict:
    """Suggest part numbers for items written without one (approved before, else Gemini + Google
    Search), each checked against the product list. Suggestions only: nothing is saved."""
    from app.part_lookup import suggest

    try:
        with connect() as conn:
            return {"items": suggest(conn, [i.model_dump() for i in req.items], req.context)}
    except ExtractionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/parts/approve")
def parts_approve(req: PartApproveRequest) -> dict:
    """A person approved a part number for a description: remember it for next time."""
    from app.part_lookup import approve

    try:
        with connect() as conn:
            return approve(conn, req.description, req.part_number, req.brand, req.source_url)
    except ExtractionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


# ---------- Punch Order (adds rows to Order_Log in "Order Mgmt System") ----------
class PunchLine(BaseModel):
    product_id: int
    quoted_qty: Decimal | None = None   # empty = same as received
    received_qty: Decimal
    unit_price: Decimal


class PunchRequest(BaseModel):
    request_id: UUID                     # made once per form by the page; the same id = the same order
    customer: str
    po_number: str
    po_date: date
    order_date: date
    enquiry_number: str = "AEE/ENQ/NA"
    lines: list[PunchLine]
    source: str | None = None
    confirm_duplicate_po: bool = False
    quote_id: int | None = None          # punched from this quotation ("Convert to order"): won when it reaches Order_Log


class SendRequest(BaseModel):
    confirm_duplicate_po: bool = False


def _order_call(fn, uname: str = ""):
    """Run fn(conn, sheet) and turn known problems into clear HTTP errors."""
    from app import quotation
    try:
        sheet = get_order_sheet()
        with connect() as conn:
            result = fn(conn, sheet)
            if isinstance(result, dict) and result.get("status") == "sent" and result.get("quote_id"):
                try:   # the order was punched from a quotation: that quotation is won now (never stops the order)
                    result["quote_no"] = quotation.order_sent(conn, result["id"], uname)
                except Exception as exc:  # noqa: BLE001
                    conn.rollback()
                    result["warning"] = ((result.get("warning") or "") + f" The quotation was not marked Won: {exc}").strip()
        if isinstance(result, dict) and result.get("status") == "sent" and type(sheet) is OrderSheet:
            _refresh_order_log()   # the new order shows in Picklist / Delivery within seconds, not 15 minutes
        return result
    except OrderError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"message": str(exc), "problems": exc.problems,
                                                                 "code": exc.code} if exc.problems or exc.code else str(exc))
    except OrderSheetError as exc:  # includes "not connected"
        raise HTTPException(status_code=503, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/orders/clients")
def orders_clients(refresh: bool = False) -> dict:
    """Client names: column A (from A2) of the client tab of the PICKLIST spreadsheet (cached 10 minutes)."""
    try:
        return client_names(get_order_sheet(), refresh=refresh)
    except OrderSheetError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


class NewClientIn(BaseModel):
    name: str = Field(max_length=200)


@app.post("/orders/clients")
def orders_add_client(req: NewClientIn) -> dict:
    """A new client typed in Punch Order, added on the user's click: APPENDED under the client list in the sheet
    (nothing written when it is already there). The activity log keeps who did it."""
    try:
        return orders.add_client(get_order_sheet(), req.name)
    except OrderError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except OrderSheetError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/orders")
def orders_punch(req: PunchRequest, request: Request) -> dict:
    """Punch an order: checked, saved here, then added to Order_Log. The answer's status is
    'sent' (with order_number) or 'failed' (with error; Retry is safe)."""
    from app import quotation

    def run(conn, sheet):
        if req.quote_id:
            try:
                quotation.check_for_order(conn, req.quote_id)
            except quotation.QuoteError as exc:
                raise OrderError(str(exc), exc.status_code)
        clients = client_names(sheet)["clients"]
        return orders.create_and_send(conn, sheet, req.model_dump(), clients)
    return _order_call(run, (_quote_user(request) or {}).get("username") or "")


@app.post("/orders/{order_id}/send")
def orders_send(order_id: int, request: Request, req: SendRequest | None = None) -> dict:
    """Retry a failed order (safe: rows are never added twice), or punch anyway after a duplicate PO warning."""
    confirm = bool(req and req.confirm_duplicate_po)
    return _order_call(lambda conn, sheet: orders.send(conn, sheet, order_id, confirm),
                       (_quote_user(request) or {}).get("username") or "")


def _read_order_log_now(conn) -> None:
    from app import dashboard
    from app.stock_sync import _run_lock
    with _run_lock:
        dashboard.sync_order_log(conn)


class PlatformDeleteIn(BaseModel):
    reason: str = ""


@app.post("/orders/{order_id}/delete-platform")
def orders_delete_platform(order_id: int, request: Request, body: PlatformDeleteIn | None = None) -> dict:
    """Delete from platform: the order's rows were deleted from Order_Log by hand. Order_Log is read again first;
    while the order is still there nothing is deleted. A copy is kept. The sheets are not touched."""
    try:
        with connect() as conn:
            return orders.delete_from_platform(conn, order_id, _read_order_log_now, _quote_user(request),
                                               body.reason if body else "")
    except OrderError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"message": str(exc), "code": exc.code} if exc.code else str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:  # Google not reachable, an incomplete read (guard), ...: nothing was deleted
        raise HTTPException(status_code=503, detail=f"Could not read Order_Log to check, nothing was deleted: {exc}. Try again in a minute.")


@app.post("/orders/read-sheet")
def orders_read_sheet() -> dict:
    """Refresh on Recent orders: read Order_Log again now (read only), so the list shows which orders are in it."""
    try:
        with connect() as conn:
            _read_order_log_now(conn)
            return {"ok": True}
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Could not read Order_Log: {exc}")


@app.post("/orders/{order_id}/cancel")
def orders_cancel(order_id: int) -> dict:
    """Cancel an order stopped as a duplicate PO (it was never written to the sheet)."""
    try:
        with connect() as conn:
            return orders.cancel(conn, order_id)
    except OrderError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/orders")
def orders_recent(limit: int = 20) -> dict:
    try:
        with connect() as conn:
            return {"orders": orders.recent(conn, max(1, min(limit, 100)))}
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/orders/{order_id}")
def orders_get(order_id: int) -> dict:
    try:
        with connect() as conn:
            return orders.get_order(conn, order_id)
    except OrderError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


# ---------- Import Stock Entry (adds rows to IMPORT IN + location tab, via the Import form's script) ----------
class ImportLine(BaseModel):
    product_id: int
    received_date: date
    quantity: Decimal
    unit_price: Decimal
    currency: str
    weight: Decimal | None = None        # required when record_weight is ticked


class ImportRequest(BaseModel):
    request_id: UUID                     # made once per form by the page; the same id = the same entry
    party: str
    invoice_no: str
    invoice_date: date
    eway_bill: str
    lines: list[ImportLine]
    source: str | None = None
    record_weight: bool = False          # ticked: every row's weight goes to IMPORT IN column S
    confirm_duplicate: bool = False


class ImportSendRequest(BaseModel):
    confirm_duplicate: bool = False


def _import_call(fn):
    try:
        sheet = get_import_sheet()
        with connect() as conn:
            return fn(conn, sheet)
    except ImportError_ as exc:
        raise HTTPException(status_code=exc.status_code, detail={"message": str(exc), "problems": exc.problems,
                                                                 "code": exc.code} if exc.problems or exc.code else str(exc))
    except ImportSheetError as exc:  # includes "not connected"
        raise HTTPException(status_code=503, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/imports/options")
def imports_options(refresh: bool = False) -> dict:
    """Party list from the Import form's dropdown (cached 10 minutes), the fixed currency list, and for each
    party whether "Record weight" starts ticked."""
    try:
        data = imports.options(get_import_sheet(), refresh=refresh)
    except ImportSheetError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    try:
        with connect() as conn:
            data["record_weight"] = imports.weight_defaults(conn, data["parties"])
            data["record_weight_rules"] = imports.weight_rules(conn)
    except Exception:  # database not reachable: the lists still work, only the automatic weight ticks are missing
        log.exception("weight settings not loaded")
        data["record_weight"], data["record_weight_rules"] = {}, []
    return data


@app.get("/imports/weights")
def imports_weights(ids: str = "") -> dict:
    """Latest known weight per product (kg per piece), for pre-filling the Weight boxes. ids = "12,34,56"."""
    product_ids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    try:
        with connect() as conn:
            return {"weights": {str(k): v for k, v in imports.last_weights(conn, product_ids).items()}}
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/imports")
def imports_save(req: ImportRequest) -> dict:
    """Save a supplier invoice: checked, saved here, then added to IMPORT IN and the location tab made."""
    def run(conn, sheet):
        return imports.create_and_send(conn, sheet, req.model_dump(), imports.options(sheet))
    return _import_call(run)


@app.post("/imports/{entry_id}/send")
def imports_send(entry_id: int, req: ImportSendRequest | None = None) -> dict:
    """Retry (safe: never added twice), save anyway after a duplicate warning, or retry only the location tab."""
    confirm = bool(req and req.confirm_duplicate)
    return _import_call(lambda conn, sheet: imports.send(conn, sheet, entry_id, confirm))


@app.post("/imports/{entry_id}/cancel")
def imports_cancel(entry_id: int) -> dict:
    try:
        with connect() as conn:
            return imports.cancel(conn, entry_id)
    except ImportError_ as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/imports")
def imports_recent(limit: int = 20) -> dict:
    try:
        with connect() as conn:
            return {"entries": imports.recent(conn, max(1, min(limit, 100)))}
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/imports/{entry_id}")
def imports_get(entry_id: int) -> dict:
    try:
        with connect() as conn:
            return imports.get_entry(conn, entry_id)
    except ImportError_ as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


class MatchRequest(BaseModel):
    part_number: str | None = Field(None, examples=["AB-1236"])
    description: str | None = Field(None, examples=["hex bolt m8"])
    client_id: int | None = None


@app.post("/match")
def match(req: MatchRequest) -> dict:
    """Find the product for a typed part number. Read-only: returns suggestions, changes nothing."""
    if not (req.part_number or "").strip() and not (req.description or "").strip():
        raise HTTPException(status_code=422, detail="Give a part number or a description to match.")
    try:
        with connect() as conn:
            return match_part(conn, req.part_number, req.description, req.client_id).to_dict()
    except DatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
