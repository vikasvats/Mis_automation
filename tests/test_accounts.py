"""Accounts page: dispatches (one per client + PO + date) and local purchases from ACCOUNTS_START_DATE, the
"entered in Tally" mark, and who may see it (admin + accounts; the accounts role sees nothing else)."""

from contextlib import contextmanager
from datetime import date, timedelta

import pyotp
import pytest
from fastapi.testclient import TestClient

from app import accounts, api, auth, auth_web
from app import dashboard as d

TODAY = date.today()
T = TODAY.strftime("%d/%m/%Y")
Y = (TODAY - timedelta(days=1)).strftime("%d/%m/%Y")
OLD = (TODAY - timedelta(days=10)).strftime("%d/%m/%Y")
MH = ["Timestamp", "SKU", "In/Out", "Date", "QTY", "Part No.", "REPL NO.", "Make", "Description", "P.O. NUMBER",
      " PARTY NAME", "INVOICE NUMBER", "", "UNIT PRICE", "PO Date/Supplier Invoice Date", "Location"]
IH = ["Timestamp", "SKU", "In/Out", "Date", "Quantity", "Invoice Date", "Invoice No.", "Part No.", "Repl No.",
      "Description", "Make", "Location", "Party Name", "Unit Price", "Currency", "INR-RS", "FACTOR"]


def m(sku, io, dt, qty, party="", j="", l="", price=""):
    return ["", sku, io, dt, qty, "P-" + sku, "", "ITR", "Thing " + sku, j, party, l, "", price, "", "BH"]


MANUAL = [MH,
          m("AE1", "Out", T, "2", "APCO INFRATECH", "PO-1", "AEE/9", "100"),      # dispatch 1 (2 items)
          m("AE2", "Out", T, "3", "APCO INFRATECH", "PO-1", "AEE/9", "50"),
          m("AE3", "Out", T, "1", "APCO INFRATECH", "PO-2", "", ""),             # dispatch 2: other PO, no price
          m("AE1", "Out", Y, "1", "KNR CONSTRUCTIONS", "4500", "AEE/8", "120"),    # dispatch 3: yesterday
          m("AE1", "Out", OLD, "5", "KNR CONSTRUCTIONS", "4400", "AEE/1", "120"),  # before the start: in Tally already
          m("AE2", "Out", T, "4", "STOCK CORRECTION", "", "", ""),              # not a sale
          m("AE1", "In", T, "10", "SINGHAL ENTERPRISES", "SE/77", "", "80"),     # purchase (invoice in J)
          m("AE2", "In", T, "2", "SINGHAL ENTERPRISES", "SE/77", "", "40"),
          m("AE3", "In", Y, "1", "APCO INFRATECH", "RETURN", "", ""),             # a return: not a purchase
          m("AE1", "In", OLD, "3", "SINGHAL ENTERPRISES", "SE/70", "", "80"),     # before the start
          ]
OL_HEAD = ["Timestamp", "Order Number", "Order Date", "Customer Name / Company", "PO Number", "PO Date", "Item Description",
           "SKU Code", "Part No.", "Make / Brand", "quoted qty", "Order Received QTY", "Unit Price", "Enquiry Number"]
ORDERS = {"header": OL_HEAD, "first_row": 2, "rows": [
    ["", "AEE/ORD/700", TODAY.isoformat() + "T00:00:00", "APCO INFRATECH", "PO-1", "", "Thing", "AE1", "P-AE1", "ITR", 2, 2, 100, ""]]}


@pytest.fixture
def data(db, monkeypatch):
    for sku in ("AE1", "AE2", "AE3"):
        db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                   "VALUES (%s, %s, %s, 'Thing', '{}', 'x')", ("P-" + sku, "P" + sku, sku))
    db.commit()
    d.sync_moves(db, manual=MANUAL, imported=[IH])
    d.sync_order_log(db, answer=ORDERS)
    monkeypatch.setenv("ACCOUNTS_START_DATE", (TODAY - timedelta(days=1)).isoformat())
    return db


def test_sales_one_line_per_dispatch(data):
    r = accounts.entries(data, "sale")
    assert r["start"] == (TODAY - timedelta(days=1)).isoformat()
    lines = {(g["party"], g["po"]): g for g in r["rows"]}
    assert set(lines) == {("APCO INFRATECH", "PO-1"), ("APCO INFRATECH", "PO-2"), ("KNR CONSTRUCTIONS", "4500")}
    a = lines[("APCO INFRATECH", "PO-1")]
    assert (len(a["items"]), a["value"], a["order_number"], a["invoice"], a["no_price"]) == (2, 350, "AEE/ORD/700", "AEE/9", False)
    assert lines[("APCO INFRATECH", "PO-2")]["no_price"] is True
    assert r["rows"][0]["date"] == TODAY.isoformat() and r["rows"][-1]["date"] == (TODAY - timedelta(days=1)).isoformat()
    assert r["counts"] == {"todo": 3, "done": 0}


def test_purchases_and_start_date(data):
    r = accounts.entries(data, "purchase")
    assert [(g["party"], g["invoice"], len(g["items"]), g["value"]) for g in r["rows"]] == [("SINGHAL ENTERPRISES", "SE/77", 2, 880)]


def test_mark_undo_and_search(data):
    k = next(g["key"] for g in accounts.entries(data, "sale")["rows"] if g["po"] == "PO-1")
    accounts.mark(data, "sale", k, "  S/1001 ", "neha")
    r = accounts.entries(data, "sale")                    # "to enter" no longer lists it
    assert k not in [g["key"] for g in r["rows"]] and r["counts"] == {"todo": 2, "done": 1}
    done = accounts.entries(data, "sale", "done")["rows"]
    assert done[0]["tally"]["voucher"] == "S/1001" and done[0]["tally"]["by"] == "neha"
    assert [g["po"] for g in accounts.entries(data, "sale", "all", "s/1001")["rows"]] == ["PO-1"]   # find by voucher
    assert [g["po"] for g in accounts.entries(data, "sale", "all", "knr")["rows"]] == ["4500"]
    accounts.undo(data, "sale", k)
    assert accounts.entries(data, "sale")["counts"] == {"todo": 3, "done": 0}
    with pytest.raises(d.DashboardError):
        accounts.mark(data, "sale", "NOT|A|KEY", "", "neha")
    with pytest.raises(d.DashboardError):
        accounts.entries(data, "nonsense")


def _sale_keys(db, status="all"):
    return {(g["party"], g["po"], g["invoice"]): g for g in accounts.entries(db, "sale", status)["rows"]}


def test_two_invoices_same_day_are_two_lines(data):
    two = MANUAL + [m("AE1", "Out", T, "1", "VPR MINING", "PO-9", "AEE/20", "10"),
                    m("AE2", "Out", T, "1", "VPR MINING", "PO-9", "AEE/21", "20")]
    d.sync_moves(data, manual=two, imported=[IH])
    lines = _sale_keys(data)
    assert ("VPR MINING", "PO-9", "AEE/20") in lines and ("VPR MINING", "PO-9", "AEE/21") in lines


def test_changed_after_entry(data):
    g = _sale_keys(data)[("APCO INFRATECH", "PO-1", "AEE/9")]
    accounts.mark(data, "sale", g["key"], "S/77", "neha")
    assert accounts.entries(data, "sale")["counts"] == {"todo": 2, "done": 1}
    # one more item sent later the same day on the same PO and invoice: back on "to enter", flagged
    more = MANUAL + [m("AE3", "Out", T, "2", "APCO INFRATECH", "PO-1", "AEE/9", "70")]
    d.sync_moves(data, manual=more, imported=[IH])
    g = _sale_keys(data)[("APCO INFRATECH", "PO-1", "AEE/9")]
    assert g["tally"]["changed"] is True and g["tally"]["items_then"] == 2 and len(g["items"]) == 3
    assert accounts.entries(data, "sale")["counts"] == {"todo": 3, "done": 0}
    accounts.mark(data, "sale", g["key"], "", "neha")                       # Tally corrected: voucher kept
    g = _sale_keys(data)[("APCO INFRATECH", "PO-1", "AEE/9")]
    assert g["tally"]["changed"] is False and g["tally"]["voucher"] == "S/77"


def test_mark_kept_when_invoice_no_is_typed_later(data):
    g = _sale_keys(data)[("APCO INFRATECH", "PO-2", "")]                    # no invoice no. in L yet
    accounts.mark(data, "sale", g["key"], "S/80", "neha")
    later = [row[:] for row in MANUAL]
    later[3][11] = "AEE/10"                                                  # L filled in afterwards
    d.sync_moves(data, manual=later, imported=[IH])
    g = _sale_keys(data)[("APCO INFRATECH", "PO-2", "AEE/10")]
    assert g["tally"] and g["tally"]["voucher"] == "S/80" and not g["tally"]["changed"]   # found by its items
    accounts.mark(data, "sale", g["key"], "", "neha")                        # moved to the new key, not doubled
    assert data.execute("SELECT count(*) AS n FROM tally_entries").fetchone()["n"] == 1
    assert accounts.undo(data, "sale", g["key"])["undone"] == 1
    assert _sale_keys(data)[("APCO INFRATECH", "PO-2", "AEE/10")]["tally"] is None


def test_same_items_on_two_invoices_stay_apart(data):
    twins = MANUAL + [m("AE1", "Out", T, "1", "KNR CONSTRUCTIONS", "PO-5", "AEE/30", "10"),
                      m("AE1", "Out", T, "1", "KNR CONSTRUCTIONS", "PO-5", "AEE/31", "10")]
    d.sync_moves(data, manual=twins, imported=[IH])
    lines = _sale_keys(data)
    accounts.mark(data, "sale", lines[("KNR CONSTRUCTIONS", "PO-5", "AEE/30")]["key"], "S/1", "neha")
    lines = _sale_keys(data)
    assert lines[("KNR CONSTRUCTIONS", "PO-5", "AEE/30")]["tally"] is not None
    assert lines[("KNR CONSTRUCTIONS", "PO-5", "AEE/31")]["tally"] is None          # its twin is still to enter


@pytest.fixture
def client(data, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "on")

    @contextmanager
    def conn():
        yield data
    monkeypatch.setattr(auth_web, "_connect", conn)
    monkeypatch.setattr(api, "connect", conn)
    return TestClient(api.app)


def _login(db, c, username, role):
    _, tmp = auth.create_user(db, username, "", role, "test")
    c.post("/auth/login", json={"username": username, "password": tmp})
    secret = c.get("/auth/setup").json()["secret"]
    assert c.post("/auth/setup", json={"new_password": "Kesar-Mango-42!", "code": pyotp.TOTP(secret).now()}).status_code == 200


def test_roles(client, data):
    c = client
    _login(data, c, "neha.acc", "accounts")
    r = c.get("/accounts/list", params={"kind": "sale"})
    assert r.status_code == 200 and r.json()["counts"]["todo"] == 3
    key = r.json()["rows"][0]["key"]
    assert c.post("/accounts/mark", json={"kind": "sale", "key": key, "voucher": "S/5"}).status_code == 200
    assert c.get("/accounts/list", params={"kind": "sale", "status": "done"}).json()["rows"][0]["tally"]["by"] == "neha.acc"
    for method, path in [("GET", "/shortages"), ("GET", "/orders/board"), ("POST", "/orders"), ("GET", "/picklist/orders"),
                         ("GET", "/products/search?q=AE1"), ("GET", "/admin/users"), ("POST", "/sync/now")]:
        assert c.request(method, path).status_code == 403, path          # Accounts page only
    assert c.get("/sync/status").status_code == 200 and c.get("/auth/me").json()["role"] == "accounts"
    c.post("/auth/logout")
    _login(data, c, "ravi.staff", "staff")
    assert c.get("/accounts/list").status_code == 403                    # staff: not the Accounts page
    assert c.get("/shortages").status_code == 200
    c.post("/auth/logout")
    _login(data, c, "the.admin", "admin")
    assert c.get("/accounts/list", params={"kind": "purchase"}).status_code == 200   # admin: everything
