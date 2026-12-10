"""Dashboard: invoice needed, pending deliveries, stock running low with suppliers, data problems."""
from datetime import date

import pytest

from app import dashboard as d
from app import stock_sync

TODAY = date(2026, 11, 23)
MH = ["Timestamp", "SKU", "In/Out", "Date", "QTY", "Part No.", "REPL NO.", "Make", "Description", "P.O. NUMBER",
      " PARTY NAME", "INVOICE NUMBER", "", "UNIT PRICE", "PO Date/Supplier Invoice Date", "Location"]
IH = ["Timestamp", "SKU", "In/Out", "Date", "Quantity", "Invoice Date", "Invoice No.", "Part No.", "Repl No.",
      "Description", "Make", "Location", "Party Name", "Unit Price", "Currency", "INR-RS", "FACTOR"]


def m(sku, io, dt, qty, party="", j="", l="", price=""):
    return ["", sku, io, dt, qty, "P-" + sku, "", "ITR", "Thing", j, party, l, "", price, "", "BH"]


MANUAL = [MH,
          m("AE1", "In", "01/04/2026", "10"),                                     # opening stock
          m("AE2", "In", "01/04/2026", "0"),                                      # opening, nothing in stock: fine
          m("AE1", "In", "20/11/2026", "5", "TAYAL BROTHERS", "", "", "100"),        # invoice needed (J blank)
          m("AE2", "In", "20/11/2026", "2", "TAYAL BROTHERS", "", "", "50"),         # same delivery
          m("AE3", "In", "21/11/2026", "4", "ANAND MOTOR HOUSE", "NEED INVOICE"),    # invoice needed (NEED INV)
          m("AE3", "In", "10/11/2026", "4", "ANAND MOTOR HOUSE", "AMH/26-27/77"),    # J has the invoice: fine
          m("AE3", "In", "11/11/2026", "4", "SUPREME", "", "SUP/9"),                # L has the invoice: fine
          m("AE3", "In", "12/11/2026", "1", "BIG CUSTOMER LTD", "RETURN"),           # a return: fine, not a supplier
          m("AE3", "In", "13/11/2026", "1", "OLD STOCK"),                           # not a purchase
          # sales
          m("AE1", "Out", "05/11/2026", "3", "Big Customer Pvt Ltd", "PO-77", "AEE/1/26-27"),
          m("AE1", "Out", "06/11/2026", "2", "BIG CUSTOMER LTD", "BY MAIL", "AEE/2/26-27"),
          m("AE2", "Out", "01/10/2026", "9", "BIG CUSTOMER LTD", "BY MAIL", "AEE/0/26-27"),   # before the order: not it
          m("AE2", "Out", "15/11/2026", "1", "BIG CUSTOMER LTD", "BY MAIL", "AEE/3/26-27"),
          # mistakes
          m("AE1", "Out", "29/10-2026", "1", "X"),
          m("AE1", "Out", "15/05/2025", "1", "X"),
          m("AE9", "", "", "", ""),
          m("AE2", "Out", "15/11/2026", "1", "BIG CUSTOMER LTD", "BY MAIL", "AEE/3/26-27"),   # typed twice
          ]
IMPORT = [IH, ["", "AE3", "In", "09/04/2026", "20", "04/02/2026", "P00292", "P-AE3", "", "Thing", "CTP", "D",
               "COSTEX TRACTOR PARTS", "2.00", "USD", "252", "126.16"]]
OL_HEAD = ["Timestamp", "Order Number", "Order Date", "Customer Name / Company", "PO Number", "PO Date", "Item Description",
           "SKU Code", "Part No.", "Make / Brand", "quoted qty", "Order Received QTY", "Unit Price", "Enquiry Number"]


def ol(order, dt, cust, po, sku, qty, price=10):
    return ["", order, dt + "T00:00:00", cust, po, "", "Thing", sku, "P-" + sku, "ITR", qty, qty, price, ""]


ORDERS = {"header": OL_HEAD, "first_row": 2, "rows": [
    ol("AEE/ORD/1", "2026-11-01", "BIG CUSTOMER LTD", "PO-77", "AE1", 10),    # 3 by PO + 2 by customer -> 5 pending
    ol("AEE/ORD/1", "2026-11-01", "BIG CUSTOMER LTD", "PO-77", "AE2", 2),     # 1 (+1 typed twice) after the order
    ol("AEE/ORD/2", "2026-11-20", "OTHER CO", 4500123.0, "AE3", 1),
]}


@pytest.fixture
def data(db):
    for sku in ("AE1", "AE2", "AE3"):
        db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                   "VALUES (%s, %s, %s, 'Thing', '{}', 'x')", ("P-" + sku, "P" + sku, sku))
    db.commit()
    stock_sync.sync_stock(db, rows=[["SKU CODE", "Closing Stock"], ["AE1", "4"], ["AE2", "0"], ["AE3", "30"]])
    d.sync_moves(db, manual=MANUAL, imported=IMPORT)
    d.sync_order_log(db, answer=ORDERS)
    return db


def test_parsing():
    assert d.parse_date("29/10-2026") is None and d.parse_date("31/10/0226") == date(226, 10, 31)
    assert d.parse_date("2026-11-23T00:00:00") == date(2026, 11, 23) and d.parse_date("31/02/2026") is None
    # typed with dashes (Sheets keeps it as text): still day first
    assert d.parse_date("10-04-2026") == date(2026, 4, 10) and d.parse_date(" 3-4-2026 ") == date(2026, 4, 3)
    assert d.parse_date("31-02-2026") is None and d.parse_date("29-10/2026") is None and d.parse_date("19/112026") is None
    assert str(d.parse_num("1,372")) == "1372" and d.parse_num("abc") is None and d.parse_num("") is None
    assert d.party_key("Big Customer Pvt. Ltd.") == d.party_key("BIG CUSTOMER LTD") == "BIGCUSTOMER"
    rows = d.parse_moves(MANUAL, "manual")
    assert rows[0]["sheet_row"] == 2 and rows[2]["party"] == "TAYAL BROTHERS"
    imp = d.parse_moves(IMPORT, "import")[0]
    assert imp["unit_price"] == 252 and imp["ref"] == "P00292" and imp["party"] == "COSTEX TRACTOR PARTS"


def test_missing_column_is_refused(db):
    with pytest.raises(d.DashboardError, match='has no "P.O. NUMBER" column'):
        d.sync_moves(db, manual=[["SKU", "In/Out", "Date", "QTY"], ["AE1", "In", "01/04/2026", "1"]], imported=IMPORT)
    assert "Not updated" in stock_sync.status(db)["moves"]["message"]


def test_invoice_needed(data):
    groups = d.invoice_needed(data)
    assert [(g["party"], len(g["items"])) for g in groups] == [("ANAND MOTOR HOUSE", 1), ("TAYAL BROTHERS", 2)]
    tayal = groups[1]
    assert tayal["value"] == 600 and tayal["rows"] == "4–5" and not tayal["marked"]
    assert groups[0]["marked"]                         # "NEED INVOICE" written in J


def test_pending_deliveries(data):
    orders = {o["order_number"]: o for o in d.pending_orders(data, TODAY)}
    o1 = {ln["sku"]: ln for ln in orders["AEE/ORD/1"]["lines"]}
    assert (o1["AE1"]["sent"], o1["AE1"]["pending"]) == (5, 5)      # 3 by PO + 2 by customer name (Pvt Ltd/LTD)
    assert "AE2" not in o1          # fully sent after the order date (the Out of 01/10 is before it: not counted)
    all_lines = {ln["sku"]: ln for ln in d._order_lines(data) if ln["order_number"] == "AEE/ORD/1"}
    assert all_lines["AE2"]["sent"] == 2 and all_lines["AE2"]["pending"] == 0
    assert o1["AE1"]["can"] == "part" and o1["AE1"]["stock"] == 4
    assert orders["AEE/ORD/2"]["po_number"] == "4500123" and orders["AEE/ORD/2"]["can"] == "all"
    assert orders["AEE/ORD/2"]["age_days"] == 3


def test_each_out_is_used_once(data):
    # a second order for the same customer and SKU: the 2 sent "BY MAIL" are already counted for order 1
    rows = ORDERS["rows"] + [ol("AEE/ORD/3", "2026-11-02", "BIG CUSTOMER LTD", "PO-78", "AE1", 1)]
    d.sync_order_log(data, answer={**ORDERS, "rows": rows})
    lines = {(o["order_number"], ln["sku"]): ln for o in d.pending_orders(data, TODAY) for ln in o["lines"]}
    assert lines[("AEE/ORD/1", "AE1")]["sent"] + lines[("AEE/ORD/3", "AE1")]["sent"] == 5


def test_matching_tolerates_how_people_type(db):
    """AEE/ORD/620: no PO in Order_Log, and "CONSTRUCTION PVT LIMITED" vs "CONSTRUCTIONS PVT LTD" in the Out rows.
    Also: Out under the plain SKU for an .OFF order, the enquiry number instead of the PO, and "BY MAIL" never
    links two different customers."""
    assert d.party_key("HARSHA CONSTRUCTION PVT LIMITED") == d.party_key("Harsha Constructions Pvt. Ltd.")
    assert d.similar_party(d.party_key("JEET DIESEL"), d.party_key("JEET DEISEL"))
    assert d.similar_party(d.party_key("ORIENTAL STRUCTURAL ENGINEERS PVT LTD"), d.party_key("ORIENTAL"))
    assert not d.similar_party(d.party_key("KNR CONSTRUCTIONS LTD"), d.party_key("KCC BUILDCON PVT LTD"))
    # typos of one name stay together; the same ending with other initials is another company
    for a, b in [("Neetu Engineering Works", "NITU ENGINEERING WORKS"), ("CHAUDHARY & BROTHERS", "CHOUDHARY AND BROTHERS"),
                 ("SHHRI SHRI JAIN DIESEL", "SHRI SHRI JAIN DIESEL"), ("HEAVY EARTHMOVING SPARE CORPORATION",
                                                                    "HEAVY ERATHMOVING SPARES CORPORATION")]:
        assert d.similar_party(d.party_key(a), d.party_key(b)), (a, b)
    for a, b in [("BGR MINING & INFRASTRUCTURE LTD", "VPR MINING INFRASTRUCTURE PVT LTD"), ("BCC BUILDCON LIMITED", "KCC BUILDCON PVT LTD"),
                 ("JPW INFRATECH PVT LTD", "J INFRATECH LTD"), ("MKC INFRASTRUCTURE LTD", "SMC INFRASTRUCTURE PVT LTD")]:
        assert not d.similar_party(d.party_key(a), d.party_key(b)), (a, b)
    assert d.ref_key("BY MAIL") == "" and d.ref_key("AEE/ENQ/NA") == "" and d.ref_key("1970-01-01T05:30:00") == ""
    manual = [MH,
              m("AE7327", "Out", "13/11/2026", "20", "HARSHA CONSTRUCTIONS PVT LTD", "KAKA26-27/POAR 226", "AEE/1904/26-27"),
              m("AE12184", "Out", "14/11/2026", "2", "PNC INFRATECH LTD", "5300100472"),
              m("AE5130", "Out", "29/08/2026", "4", "BRN INFRASTRUCTURES", "AEE/ENQ/26-27/6352"),
              m("AE9", "Out", "20/11/2026", "3", "SOMEONE ELSE", "BY MAIL")]
    head = OL_HEAD
    rows = [ol("AEE/ORD/620", "2026-11-13", "HARSHA CONSTRUCTION PVT LIMITED", "", "AE7327", 20),
            ol("AEE/ORD/005", "2026-11-10", "PNC INFRATECH LTD", "5300100472", "AE12184.OFF", 2),
            ol("AEE/ORD/061", "2026-08-28", "BANSAL CONSTRUCTION WORKS PVT LTD", "04150-PITHM-26-27", "AE5130", 4),
            ol("AEE/ORD/700", "2026-11-19", "SHREEJI EARTHMOVERS", "BY MAIL", "AE9", 3)]
    rows[2][13] = "AEE/ENQ/26-27/6352"
    d.sync_moves(db, manual=manual, imported=IMPORT)
    d.sync_order_log(db, answer={"header": head, "rows": rows, "first_row": 2})
    sent = {ln["order_number"]: ln["sent"] for ln in d._order_lines(db)}
    assert sent == {"AEE/ORD/620": 20, "AEE/ORD/005": 2, "AEE/ORD/061": 4, "AEE/ORD/700": 0}


def test_invoice_po_digits_and_punched_after_dispatch(db):
    manual = [MH,
              # invoice AEE/10: one row has the PO, the other row of the same invoice not -> same order
              m("AE1", "Out", "05/11/2026", "2", "ALPHA", "4500111", "AEE/10/26-27"),
              m("AE2", "Out", "05/11/2026", "3", "ALPHA", "BY MAIL", "AEE/10/26-27"),
              # PO typed with an extra "PO", same customer
              m("AE3", "Out", "17/08/2026", "4", "BANSAL CONSTRUCTION WORKS PVT LTD", "04150-PITHM-PO-26-27"),
              # same digits but another customer: never taken
              m("AE4", "Out", "17/08/2026", "4", "SOMEBODY", "04150-XX-26-27"),
              # sent 3 days before the order was punched
              m("AE5", "Out", "10/11/2026", "6", "GAMMA", "BY HAND")]
    rows = [ol("AEE/ORD/1", "2026-11-04", "ALPHA", "4500111", "AE1", 2),
            ol("AEE/ORD/1", "2026-11-04", "ALPHA", "4500111", "AE2", 3),
            ol("AEE/ORD/2", "2026-08-18", "BANSAL CONSTRUCTION WORKS PVT LTD", "04150-PITHM-26-27", "AE3", 4),
            ol("AEE/ORD/2", "2026-08-18", "BANSAL CONSTRUCTION WORKS PVT LTD", "04150-PITHM-26-27", "AE4", 4),
            ol("AEE/ORD/3", "2026-11-13", "GAMMA", "", "AE5", 6),
            ol("AEE/ORD/3", "2026-11-13", "GAMMA", "", "AE6", 1),
            ol("AEE/ORD/3", "2026-11-13", "GAMMA", "", "AE6", 1),
            ol("AEE/ORD/4", "2026-11-13", "GAMMA", "", "AE7", 24),     # 24 + 10 ordered, 24 sent: double punch?
            ol("AEE/ORD/4", "2026-11-13", "GAMMA", "", "AE7", 10),
            ol("AEE/ORD/4", "2026-11-13", "GAMMA", "", "AE8", 2),      # 2 + 2 ordered, 4 sent: really twice
            ol("AEE/ORD/4", "2026-11-13", "GAMMA", "", "AE8", 2)]
    manual += [m("AE7", "Out", "14/11/2026", "24", "GAMMA", "BY HAND"), m("AE8", "Out", "14/11/2026", "4", "GAMMA", "X")]
    d.sync_moves(db, manual=manual, imported=IMPORT)
    d.sync_order_log(db, answer={"header": OL_HEAD, "rows": rows, "first_row": 2})
    got = {(ln["order_number"], ln["sku"]): ln for ln in d._order_lines(db)}
    assert got[("AEE/ORD/1", "AE2")]["sent"] == 3                          # via the invoice
    assert got[("AEE/ORD/2", "AE3")]["sent"] == 4                          # PO typed differently
    assert got[("AEE/ORD/2", "AE4")]["sent"] == 0 and got[("AEE/ORD/2", "AE4")]["why"] == "none"
    assert got[("AEE/ORD/3", "AE5")]["sent"] == 6                          # punched after dispatching
    assert got[("AEE/ORD/3", "AE6")]["repeated"]
    flagged = {r["sku"] for r in d.data_problems(db, TODAY)["rows"] if r["kind"] == "Possible double punch"}
    assert flagged == {"AE7"}                       # AE6 (nothing sent yet) and AE8 (all sent) are not flagged


def test_stock_goes_to_the_oldest_order_first_for_buying_only(db):
    """SHARED (Shortages / to-buy list): the stock goes to the oldest order first. LIVE (Picklist / Orders Dashboard,
    the user's choice 2026-11-27): every order sees the whole live stock, nothing kept for older orders."""
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
               "VALUES ('P-AE1', 'PAE1', 'AE1', 'x', '{}', 'x')")
    db.commit()
    stock_sync.sync_stock(db, rows=[["SKU CODE", "Closing Stock"], ["AE1", "4"]])
    d.sync_moves(db, manual=[MH, m("AE9", "Out", "01/11/2026", "1", "Z", "J")], imported=IMPORT)
    rows = [ol("AEE/ORD/2", "2026-11-10", "B", "PO-2222", "AE1", 4),
            ol("AEE/ORD/1", "2026-11-05", "A", "PO-1111", "AE1", 3),
            ol("AEE/ORD/3", "2026-11-12", "C", "75", "AE1", 1)]
    d.sync_order_log(db, answer={"header": OL_HEAD, "rows": rows, "first_row": 2})
    pend = d.pending_orders(db, TODAY)
    shared = {o["order_number"]: (o["lines"][0]["can_shared"], o["lines"][0]["free_shared"]) for o in pend}
    assert shared == {"AEE/ORD/1": ("all", 4), "AEE/ORD/2": ("part", 1), "AEE/ORD/3": ("none", 0)}
    live = {o["order_number"]: (o["lines"][0]["can"], o["lines"][0]["free"]) for o in pend}
    assert live == {"AEE/ORD/1": ("all", 4), "AEE/ORD/2": ("all", 4), "AEE/ORD/3": ("all", 4)}
    assert "kept_for_older" not in pend[0]["lines"][0]
    # the Picklist of the newest order: all 4 in stock for it, nothing to buy there
    p3 = next(ln for ln in d.picklist(db, "AEE/ORD/3")["lines"] if ln["sku"] == "AE1")
    assert (p3["free"], p3["status"], p3["short"]) == (4, "all", 0)
    # Shortages still counts all open orders together: 3 + 4 + 1 = 8 needed, 4 in stock (oldest first: ORD/1 gets 3,
    # ORD/2 gets 1) -> ORD/2 short 3, ORD/3 short 1 = 4 to buy
    short = {o["order_number"]: o["lines"][0]["short"] for o in d.shortages(db)["orders"]}
    assert short == {"AEE/ORD/2": 3, "AEE/ORD/3": 1}
    d.decide(db, "AEE/ORD/1", ["AE1"], close=True)            # closed: its stock is free for the next order
    can = {o["order_number"]: o["lines"][0]["can_shared"] for o in d.pending_orders(db, TODAY)}
    assert can["AEE/ORD/2"] == "all" and can["AEE/ORD/3"] == "none"


def test_same_sku_on_two_rows_of_one_order_shares_the_live_stock(db):
    """Live stock is not held for OTHER orders, but two rows of ONE order with the same SKU share it."""
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
               "VALUES ('P-AE1', 'PAE1', 'AE1', 'x', '{}', 'x')")
    db.commit()
    stock_sync.sync_stock(db, rows=[["SKU CODE", "Closing Stock"], ["AE1", "3"]])
    d.sync_moves(db, manual=[MH, m("AE9", "Out", "01/11/2026", "1", "Z", "J")], imported=IMPORT)
    rows = [ol("AEE/ORD/5", "2026-11-10", "B", "PO-5", "AE1", 2), ol("AEE/ORD/5", "2026-11-10", "B", "PO-5", "AE1", 2),
            ol("AEE/ORD/4", "2026-11-01", "A", "PO-4", "AE1", 3)]
    d.sync_order_log(db, answer={"header": OL_HEAD, "rows": rows, "first_row": 2})
    by = {(o["order_number"], ln["sheet_row"]): (ln["free"], ln["can"]) for o in d.pending_orders(db, TODAY) for ln in o["lines"]}
    assert by[("AEE/ORD/5", 2)] == (3, "all") and by[("AEE/ORD/5", 3)] == (1, "part")   # 2 + 2 out of 3
    assert by[("AEE/ORD/4", 4)] == (3, "all")                                             # the older order: not reduced


def test_short_po_never_links_another_customer(db):
    manual = [MH, m("AE1", "Out", "10/11/2026", "2", "SOMEONE ELSE", "75")]
    d.sync_moves(db, manual=manual, imported=IMPORT)
    d.sync_order_log(db, answer={"header": OL_HEAD, "first_row": 2,
                                 "rows": [ol("AEE/ORD/643", "2026-11-05", "PLR Projects Pvt Ltd", "75", "AE1", 2)]})
    assert d._order_lines(db)[0]["sent"] == 0


def test_incomplete_order_log_rows_and_sales_rate(data):
    rows = ORDERS["rows"] + [ol("AEE/ORD/56", "2026-11-02", "", "0300-01", "AE1", 1)]
    d.sync_order_log(data, answer={**ORDERS, "rows": rows})
    probs = [r for r in d.data_problems(data, TODAY)["rows"] if r["kind"] == "Order_Log row incomplete"]
    assert len(probs) == 1 and "customer name blank" in probs[0]["detail"]
    # 365 days asked, but the sheet's first Out is 01/10/2026: the rate uses the 54 days that have data
    a1 = {r["sku"]: r for r in d.running_low(data, days=365, cover_days=400, min_times=1, today=TODAY)}["AE1"]
    assert a1["per_month"] == round(5 / 54 * 30, 1)


def test_management_closes_and_reopens(data):
    assert d.decide(data, "AEE/ORD/1", ["ae1"], close=True, note="customer cancelled") == 1
    o = next(o for o in d.pending_orders(data, TODAY) if o["order_number"] == "AEE/ORD/1")
    ln = next(ln for ln in o["lines"] if ln["sku"] == "AE1")
    assert ln["closed"] and ln["closed_note"] == "customer cancelled" and o["open_lines"] == 0 and o["can"] == "closed"
    assert d.running_low(data, today=TODAY) == [] or all("orders" not in r["reasons"] or r["sku"] != "AE1"
                                                         for r in d.running_low(data, today=TODAY))
    d.decide(data, "AEE/ORD/1", ["AE1"], close=False)
    assert not data.execute("SELECT * FROM order_line_decisions").fetchall()
    with pytest.raises(d.DashboardError, match="not in order"):
        d.decide(data, "AEE/ORD/1", ["AE77"], close=True)


def test_running_low_and_suppliers(data):
    low = {r["sku"]: r for r in d.running_low(data, days=90, cover_days=30, min_times=2, today=TODAY)}
    a1 = low["AE1"]
    assert "orders" in a1["reasons"] and a1["pending"] == 5 and a1["short"] == 1     # 5 ordered, 4 in stock
    assert a1["suppliers"][0]["party"] == "TAYAL BROTHERS"
    sup = d.suppliers(data, ["AE3"])["AE3"]
    names = [s["party"] for s in sup]
    assert names[0] == "ANAND MOTOR HOUSE"                                           # the last one bought
    assert "COSTEX TRACTOR PARTS" in names and sup[names.index("COSTEX TRACTOR PARTS")]["import"]
    assert "BIG CUSTOMER LTD" not in names and "OLD STOCK" not in names              # a return, not a purchase
    assert "AE3" not in low                                                          # 30 in stock, never sold


def test_data_problems(data):
    p = d.data_problems(data, TODAY)
    kinds = {(r["row"], r["kind"]) for r in p["rows"]}
    assert (15, "Date not valid") in kinds and (16, "Date outside this year") in kinds
    assert (17, "In/Out blank") in kinds and (17, "Date blank") in kinds and (17, "SKU not in ITEM LIST") in kinds
    assert (18, "Possible double entry") in kinds
    assert not any(r["row"] in (2, 3) for r in p["rows"])                           # opening rows are fine


def test_cut_off_read_keeps_the_copy(data):
    big = [MH] + [m(f"AE{i}", "Out", "01/11/2026", "1", "X", "J") for i in range(200)]
    d.sync_moves(data, manual=big, imported=IMPORT)
    with pytest.raises(d.DashboardError, match="incomplete"):
        d.sync_moves(data, manual=big[:50], imported=IMPORT)
    assert data.execute("SELECT count(*) AS n FROM stock_moves").fetchone()["n"] == 201


def test_overview_and_api(data, monkeypatch):
    o = d.overview(data, today=TODAY)
    assert o["summary"]["invoice_groups"] == 2 and o["summary"]["pending_orders"] >= 1
    from fastapi.testclient import TestClient
    from app import api
    from contextlib import contextmanager

    @contextmanager
    def conn():
        yield data
    monkeypatch.setattr(api, "connect", conn)
    c = TestClient(api.app)
    assert c.get("/dashboard").status_code == 200
    r = c.post("/dashboard/decision", json={"order_number": "AEE/ORD/1", "skus": ["AE1"], "close": True})
    assert r.status_code == 200 and r.json() == {"changed": 1}
    assert c.post("/dashboard/decision", json={"order_number": "AEE/ORD/9", "skus": ["AE1"], "close": True}).status_code == 422


def test_picklist(data, monkeypatch):
    data.execute("""UPDATE products SET extra = '{"LOCATION": "BH/44", "REPL. NO.": "R-1", "MAKE": "ITR"}' WHERE sku = 'AE1'""")
    data.commit()
    # order 1 (AE1: 5 of 10 still to send, stock 4) + order 2 (AE3, all in stock)
    assert [o["order_number"] for o in d.picklist_orders(data)] == ["AEE/ORD/2", "AEE/ORD/1"]
    # "1" = order AEE/ORD/1 first; order 2 only because its PO 4500123 has a 1 in it
    assert [o["order_number"] for o in d.picklist_orders(data, "1")] == ["AEE/ORD/1", "AEE/ORD/2"]
    assert [o["order_number"] for o in d.picklist_orders(data, "other")] == ["AEE/ORD/2"]
    p = d.picklist(data, "aee/ord/1")
    lines = {ln["sku"]: ln for ln in p["lines"]}
    a1 = lines["AE1"]
    assert (a1["location"], a1["repl_no"], a1["ordered"], a1["sent"], a1["to_send"]) == ("BH/44", "R-1", 10, 5, 5)
    assert (a1["stock"], a1["free"], a1["pick"], a1["status"]) == (4, 4, 4, "part")
    assert lines["AE2"]["status"] == "sent" and lines["AE2"]["pick"] == 0
    assert p["counts"]["part"] == 1 and p["counts"]["sent"] == 1 and p["po_number"] == "PO-77"
    st = {o["order_number"]: o for o in d.picklist_orders(data)}
    assert (st["AEE/ORD/1"]["state"], st["AEE/ORD/1"]["left"], st["AEE/ORD/1"]["items"]) == ("part", 1, 2)
    assert st["AEE/ORD/1"]["value_left"] == 50                     # 5 still to send x 10
    assert st["AEE/ORD/2"]["state"] == "none"                     # punched, nothing sent yet
    assert [o["order_number"] for o in d.picklist_orders(data, state="none")] == ["AEE/ORD/2"]
    d.decide(data, "AEE/ORD/1", ["AE1"], close=True, note="cancelled")
    assert {o["order_number"]: o["state"] for o in d.picklist_orders(data)}["AEE/ORD/1"] == "done"  # rest won't go
    a1 = {ln["sku"]: ln for ln in d.picklist(data, "AEE/ORD/1")["lines"]}["AE1"]
    assert a1["status"] == "closed" and a1["pick"] == 0 and a1["closed_note"] == "cancelled"
    with pytest.raises(d.DashboardError):
        d.picklist(data, "AEE/ORD/99")

    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from app import api

    @contextmanager
    def conn():
        yield data
    monkeypatch.setattr(api, "connect", conn)
    c = TestClient(api.app)
    assert c.get("/picklist", params={"order": "AEE/ORD/2"}).json()["lines"][0]["status"] == "all"
    assert c.get("/picklist", params={"order": "AEE/ORD/99"}).status_code == 404   # not punched here: no sheet read
    assert c.get("/picklist/orders", params={"q": "PO-77"}).json()["orders"][0]["order_number"] == "AEE/ORD/1"


def test_shortages(data, monkeypatch):
    from app import local_purchase as lp
    # order 1: AE1 5 to send, stock 4 -> short 1 (low); AE2 all sent; order 2: AE3 in stock -> not listed
    s = d.shortages(data)
    assert [o["order_number"] for o in s["orders"]] == ["AEE/ORD/1"]
    o = s["orders"][0]
    assert (o["customer"], o["po_number"], o["items"], o["worst"]) == ("BIG CUSTOMER LTD", "PO-77", 2, "low")
    [a1] = o["lines"]
    assert (a1["sku"], a1["to_send"], a1["free"], a1["short"], a1["buying"], a1["kind"]) == ("AE1", 5, 4, 1, 0, "low")
    assert a1["supplier"]["party"] == "TAYAL BROTHERS" and a1["supplier"]["last_rate"] == 100   # not OLD STOCK
    assert a1["location"] == "" and a1["known"] is True
    assert s["counts"] == {"orders": 1, "out": 0, "low": 1, "buy": 0, "value": 10}            # 1 short x 10
    # same figures as the Picklist
    assert {ln["sku"]: ln["short"] for ln in d.picklist(data, "AEE/ORD/1")["lines"]}["AE1"] == 1

    data.execute("UPDATE product_stock SET closing_stock = 0 WHERE sku = 'AE1'"); data.commit()
    a1 = d.shortages(data)["orders"][0]["lines"][0]
    assert (a1["free"], a1["short"], a1["kind"]) == (0, 5, "out")
    lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 2}])          # part of it on the buy list
    a1 = d.shortages(data)["orders"][0]["lines"][0]
    assert (a1["buying"], a1["kind"]) == (2, "out")
    lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 5}])          # all of it: "on buy list"
    s = d.shortages(data)
    assert s["orders"][0]["lines"][0]["kind"] == "buy" and s["counts"]["buy"] == 1 and s["orders"][0]["worst"] == "buy"

    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from app import api

    @contextmanager
    def conn():
        yield data
    monkeypatch.setattr(api, "connect", conn)
    r = TestClient(api.app).get("/shortages")
    assert r.status_code == 200 and r.json()["orders"][0]["order_number"] == "AEE/ORD/1"

    d.decide(data, "AEE/ORD/1", ["AE1"], close=True, note="won't deliver")   # closed items are not shortages
    assert d.shortages(data)["orders"] == []


def test_orders_board(data, monkeypatch):
    from app import local_purchase as lp
    b = {o["order_number"]: o for o in d.orders_board(data)["orders"]}
    o1, o2 = b["AEE/ORD/1"], b["AEE/ORD/2"]
    assert list(b) == ["AEE/ORD/2", "AEE/ORD/1"]                        # the newest first
    # order 1: AE1 ordered 10, sent 5, 4 free -> 1 to buy (low); AE2 fully sent (not a line any more)
    assert (o1["state"], o1["items"], o1["sent_items"]) == ("part", 2, 1)
    [a1] = o1["lines"]
    assert (a1["sku"], a1["ordered"], a1["sent"], a1["to_send"], a1["free"], a1["short"], a1["kind"]) == ("AE1", 10, 5, 5, 4, 1, "low")
    # order 2: AE3 in stock -> ready, nothing to buy
    assert [(l["sku"], l["kind"], l["short"]) for l in o2["lines"]] == [("AE3", "ready", 0)] and o2["state"] == "none"
    lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 1}])
    assert d.orders_board(data)["orders"][1]["lines"][0]["buying"] == 1
    d.decide(data, "AEE/ORD/1", ["AE1"], close=True, note="won't deliver")   # nothing left -> completed card
    o1 = {o["order_number"]: o for o in d.orders_board(data)["orders"]}["AEE/ORD/1"]
    assert o1["state"] == "done" and o1["lines"] == []
    assert (o1["sent_items"], o1["closed_items"]) == (1, 1)     # AE2 sent; AE1 "won't deliver" is not counted as sent

    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from app import api

    @contextmanager
    def conn():
        yield data
    monkeypatch.setattr(api, "connect", conn)
    r = TestClient(api.app).get("/orders/board")
    assert r.status_code == 200 and [o["order_number"] for o in r.json()["orders"]] == ["AEE/ORD/2", "AEE/ORD/1"]


def test_shortages_repeated_sku_and_placeholders(data):
    # order 5: AE2 on two rows at different prices (one item, value row by row); "X" on two rows = two DIFFERENT
    # unknown items (never merged, never offered for buying)
    rows = ORDERS["rows"] + [ol("AEE/ORD/5", "2026-11-22", "FIVE LTD", "PO-5555", "AE2", 2, 100),
                             ol("AEE/ORD/5", "2026-11-22", "FIVE LTD", "PO-5555", "AE2", 3, 10),
                             ol("AEE/ORD/5", "2026-11-22", "FIVE LTD", "PO-5555", "X", 4, 50),
                             ol("AEE/ORD/5", "2026-11-22", "FIVE LTD", "PO-5555", "X", 6, 70)]
    d.sync_order_log(data, answer={**ORDERS, "rows": rows})
    o5 = {o["order_number"]: o for o in d.shortages(data)["orders"]}["AEE/ORD/5"]
    ae2 = [x for x in o5["lines"] if x["sku"] == "AE2"]
    xs = [x for x in o5["lines"] if x["sku"] == "X"]
    assert len(ae2) == 1 and ae2[0]["short"] == 5 and ae2[0]["value"] == 230 and ae2[0]["prices_differ"]   # 2x100 + 3x10
    assert sorted(x["short"] for x in xs) == [4, 6] and all(not x["known"] for x in xs)
    assert len({x["row_key"] for x in xs}) == 2 and all(x["supplier"] is None for x in xs)
    assert o5["value"] == 230 + 4 * 50 + 6 * 70
    board = {o["order_number"]: o for o in d.orders_board(data)["orders"]}["AEE/ORD/5"]
    assert {(x["sku"], x["known"]) for x in board["lines"]} == {("AE2", True), ("X", False)}


def test_to_buy_item_not_needed_any_more(data):
    from app import local_purchase as lp
    lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 1}, {"sku": "AE2", "qty": 1}])
    why = lambda: {r["sku"]: r["not_needed"] for r in lp.list_requests(data)}  # noqa: E731
    assert why() == {"AE1": "", "AE2": "sent"}              # AE1: 5 to send, 4 free -> still needed; AE2 all sent
    stock_sync.sync_stock(data, rows=[["SKU CODE", "Closing Stock"], ["AE1", "9"], ["AE2", "0"], ["AE3", "30"]])
    assert why()["AE1"] == "stock"                           # stock arrived (any way): the order is covered now
    d.decide(data, "AEE/ORD/1", ["AE1"], close=True, note="customer cancelled")
    assert why()["AE1"] == "closed"                          # "won't deliver"
    assert all(r["not_needed"] == "" for r in lp.list_requests(data, "done"))   # only open items are checked
    assert {r["status"] for r in lp.list_requests(data)} == {"open"}           # nothing removed by itself


def test_cached_until_the_data_changes(data):
    from app import local_purchase as lp
    calls = []

    def work(conn):
        calls.append(1)
        return d.orders_board(conn)
    a = d.cached(data, "t", work)
    b = d.cached(data, "t", work)
    assert a is b and len(calls) == 1                              # nothing changed: the kept result
    lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 1}])  # the to-buy list changed
    c = d.cached(data, "t", work)
    assert len(calls) == 2 and c["orders"][1]["lines"][0]["buying"] == 1
    stock_sync.sync_stock(data, rows=[["SKU CODE", "Closing Stock"], ["AE1", "9"], ["AE2", "0"], ["AE3", "30"]])   # a sheet read
    d.cached(data, "t", work)
    assert len(calls) == 3
    d.decide(data, "AEE/ORD/1", ["AE1"], close=True, note="x")     # a "won't deliver" decision
    d.cached(data, "t", work)
    assert len(calls) == 4


def test_local_purchase_list(data, monkeypatch):
    from app import local_purchase as lp
    today = date.today().strftime("%d/%m/%Y")
    d.sync_moves(data, manual=MANUAL + [m("AE1", "In", today, "1", "SUPER SPARES", "SS/12")], imported=IMPORT)
    a1 = {ln["sku"]: ln for ln in d.picklist(data, "AEE/ORD/1")["lines"]}["AE1"]
    assert (a1["status"], a1["short"], a1["buying"]) == ("part", 1, None)   # 5 to send, 4 free (IMS stock) -> buy 1
    data.execute("UPDATE product_stock SET closing_stock = 3 WHERE sku = 'AE1'"); data.commit()
    a1 = {ln["sku"]: ln for ln in d.picklist(data, "AEE/ORD/1")["lines"]}["AE1"]
    assert (a1["free"], a1["short"]) == (3, 2)                              # 5 to send - 3 free = buy 2

    assert lp.add_requests(data, "aee/ord/1", [{"sku": "ae1", "qty": 2}]) == {"added": 1, "updated": 0}
    assert lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": "3"}]) == {"added": 0, "updated": 1}
    assert {ln["sku"]: ln for ln in d.picklist(data, "AEE/ORD/1")["lines"]}["AE1"]["buying"] == 3
    with pytest.raises(d.DashboardError, match="not in order"):
        lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE3", "qty": 1}])
    with pytest.raises(d.DashboardError, match="more than 0"):
        lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 0}])

    [it] = lp.list_requests(data)
    assert (it["order_number"], it["customer"], it["sku"], it["qty"], it["stock"]) == ("AEE/ORD/1", "BIG CUSTOMER LTD", "AE1", 3, 3)
    assert it["suppliers"][0]["party"] == "SUPER SPARES" and "TAYAL BROTHERS" in [s["party"] for s in it["suppliers"]]
    assert [(c["party"], c["qty"], c["invoice"]) for c in it["came_in"]] == [("SUPER SPARES", 1, "SS/12")]

    lp.set_qty(data, it["id"], 4)
    assert lp.set_status(data, [it["id"]], "bought") == 1
    assert lp.list_requests(data) == [] and lp.list_requests(data, "done")[0]["status"] == "bought"
    with pytest.raises(d.DashboardError, match="Only an open item"):
        lp.set_qty(data, it["id"], 5)
    lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 1}])          # asked again after buying: a new item
    with pytest.raises(d.DashboardError, match="already on the open list"):
        lp.set_status(data, [it["id"]], "open")

    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from app import api

    @contextmanager
    def conn():
        yield data
    monkeypatch.setattr(api, "connect", conn)
    c = TestClient(api.app)
    r = c.post("/purchase/requests", json={"order_number": "AEE/ORD/2", "items": [{"sku": "AE3", "qty": 1}]})
    assert r.status_code == 200 and r.json() == {"added": 1, "updated": 0}
    assert c.post("/purchase/requests", json={"order_number": "AEE/ORD/2", "items": [{"sku": "AE1", "qty": 1}]}).status_code == 422
    items = c.get("/purchase/requests").json()["items"]
    assert [i["sku"] for i in items] == ["AE3", "AE1"]
    assert c.post("/purchase/requests/status", json={"ids": [items[0]["id"]], "status": "cancelled"}).json() == {"changed": 1}
    assert c.post(f"/purchase/requests/{items[1]['id']}/qty", json={"qty": -1}).status_code == 422


def test_local_purchase_received_closes_by_itself(data):
    """What came In (In/Out) is matched to the to-buy items: same SKU, a supplier, on/after the day asked;
    each In row used once, the oldest request first. Full quantity in -> bought by the platform."""
    from app import local_purchase as lp
    data.execute("UPDATE product_stock SET closing_stock = 0 WHERE sku IN ('AE1', 'AE3')"); data.commit()
    rows = ORDERS["rows"] + [ol("AEE/ORD/3", "2026-11-22", "THIRD CO", "PO-3333", "AE1", 4)]
    d.sync_order_log(data, answer={**ORDERS, "rows": rows})
    lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 5}])     # asked first
    lp.add_requests(data, "AEE/ORD/3", [{"sku": "AE1", "qty": 4}])
    lp.add_requests(data, "AEE/ORD/2", [{"sku": "AE3", "qty": 1}])
    today = date.today().strftime("%d/%m/%Y")
    d.sync_moves(data, manual=MANUAL + [
        m("AE1", "In", today, "6", "GRAND EXPORT", "NEED INVOICE", "", "0"),   # 5 -> order 1, 1 -> order 3
        m("AE3", "In", today, "1", "INTERNAL TRANSFER", "For VPR"),           # not a purchase
        m("AE3", "In", today, "1", "BIG CUSTOMER LTD", "RETURN"),             # not a purchase
    ], imported=IMPORT)
    items = {i["order_number"]: i for i in lp.list_requests(data)}
    o1, o3, o2 = items["AEE/ORD/1"], items["AEE/ORD/3"], items["AEE/ORD/2"]
    assert (o1["received"], o1["left"]) == (5, 0) and (o3["received"], o3["left"]) == (1, 3)
    assert o1["came_in"][0]["need_invoice"] and o1["came_in"][0]["no_price"]
    assert o2["received"] == 0
    assert lp.mark_received(data) == 1                                   # only order 1 got its full quantity
    assert [i["order_number"] for i in lp.list_requests(data)] == ["AEE/ORD/2", "AEE/ORD/3"]
    done = lp.list_requests(data, "done")[0]
    assert (done["order_number"], done["bought_how"]) == ("AEE/ORD/1", "auto")
    # put back on the list by hand: the platform must not close it again by itself
    lp.set_status(data, [done["id"]], "open")
    assert lp.mark_received(data) == 0
    assert {i["order_number"]: i for i in lp.list_requests(data)}["AEE/ORD/1"]["auto_off"] is True
    # INTERNAL TRANSFER is no supplier
    assert "INTERNAL TRANSFER" not in [s["party"] for s in d.suppliers(data, ["AE3"]).get("AE3", [])]


def test_non_suppliers_are_never_purchases(data):
    """STOCK CORRECTION, ITR CONVERT, Internal Stock ...: no supplier invoice needed, never 'the last supplier', and
    never 'came in' for a to-buy item (only OLD STOCK / INTERNAL TRANSFER were left out before)."""
    from app import local_purchase as lp
    lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 2}])
    today = date.today().strftime("%d/%m/%Y")
    d.sync_moves(data, manual=MANUAL + [
        m("AE1", "In", today, "5", "STOCK CORRECTION"),                      # J and L blank
        m("AE1", "In", today, "1", "ITR CONVERT", "", "", "9"),
        m("AE1", "In", today, "1", "Internal Stock"),
        m("AE1", "In", today, "1", "REVERSE BOM")], imported=IMPORT)
    assert {g["party"] for g in d.invoice_needed(data)} == {"ANAND MOTOR HOUSE", "TAYAL BROTHERS"}
    assert not {s["party"] for s in d.suppliers(data, ["AE1"])["AE1"]} & {"STOCK CORRECTION", "ITR CONVERT", "Internal Stock", "REVERSE BOM"}
    [item] = lp.list_requests(data)
    assert item["received"] == 0 and item["came_in"] == []
    assert lp.mark_received(data) == 0 and lp.list_requests(data)[0]["status"] == "open"   # not "bought" by a correction


class FakeLPSheet:
    """Stands in for LocalPurchaseApi.gs: remembers request ids like the script does."""
    def __init__(self, parties=("GRAND EXPORT", "TAYAL BROTHERS", "OLD STOCK", "INTERNAL TRANSFER", "STOCK CORRECTION"), new=True):
        self._parties, self.saved, self.calls, self.dup, self.fail = list(parties), {}, [], False, None
        self.k_checked = new          # the updated script (checks column K before writing)

    def parties(self):
        return list(self._parties)

    def save(self, request_id, entry, confirm_duplicate, check_only=False):
        self.calls.append((request_id, entry, confirm_duplicate, check_only))
        if self.fail:
            raise self.fail
        if check_only:
            return {"status": "ok", "check_only": True, "first_row": 24000, "rows": len(entry["items"])}
        if request_id in self.saved:
            return self.saved[request_id]
        if self.dup and not confirm_duplicate:
            return {"status": "duplicate_invoice", "rows": 2, "first_row": 100}
        ans = {"status": "ok", "first_row": 24000 + len(self.saved) * 10, "rows": len(entry["items"])}
        self.saved[request_id] = ans
        return ans


def test_enter_purchase_saves_to_in_out(data):
    import uuid
    from app import local_purchase as lp
    lp.clear_parties_cache()
    sheet = FakeLPSheet()
    rows = ORDERS["rows"] + [ol("AEE/ORD/3", "2026-11-22", "THIRD CO", "PO-3333", "AE1", 4)]
    d.sync_order_log(data, answer={**ORDERS, "rows": rows})
    lp.add_requests(data, "AEE/ORD/1", [{"sku": "AE1", "qty": 5}])
    lp.add_requests(data, "AEE/ORD/3", [{"sku": "AE1", "qty": 4}])
    ids = [i["id"] for i in sorted(lp.list_requests(data), key=lambda i: i["id"])]

    p = lp.parties(sheet, data, ["AE1"])
    assert "OLD STOCK" not in p["parties"] and "INTERNAL TRANSFER" not in p["parties"] and "STOCK CORRECTION" not in p["parties"]
    assert p["suggested"][0] == "TAYAL BROTHERS"            # AE1 was last bought from TAYAL BROTHERS

    today = date(2026, 11, 23)
    base = {"party": "GRAND EXPORT", "invoice_no": "NEED INVOICE", "invoice_date": "2026-11-23",
            "items": [{"sku": "ae1", "qty": 7, "unit_price": 0, "request_ids": ids}]}
    rid = str(uuid.uuid4())
    for bad, msg in [({"party": "NEW PARTY"}, "not in the party list"), ({"party": "OLD STOCK"}, "not in the party list"),
                     ({"invoice_no": " "}, "invoice number"), ({"invoice_date": "2026-11-24"}, "future"),
                     ({"items": [{"sku": "AE404", "qty": 1, "unit_price": 1}]}, "not in the ITEM LIST"),
                     ({"items": [{"sku": "AE1", "qty": 0, "unit_price": 1}]}, "more than 0"),
                     ({"items": [{"sku": "AE1", "qty": 1, "unit_price": 1}, {"sku": "AE1", "qty": 1, "unit_price": 1}]}, "two rows")]:
        with pytest.raises(d.DashboardError, match=msg):
            lp.save_entry(data, sheet, {**base, **bad, "request_id": rid}, today)
    assert sheet.calls == []                                # nothing reached the sheet

    chk = lp.save_entry(data, sheet, {**base, "request_id": rid, "check_only": True}, today)
    assert chk["check_only"] and sheet.calls[-1][3] is True and sheet.saved == {}

    r = lp.save_entry(data, sheet, {**base, "request_id": rid}, today)
    assert (r["status"], r["first_row"], r["rows"], r["closed"]) == ("ok", 24000, 1, 1)   # 7 = 5 (order 1) + 2 of 4
    sent = sheet.calls[-1][1]
    assert sent == {"party": "GRAND EXPORT", "invoice_no": "NEED INVOICE", "invoice_date": "2026-11-23",
                    "items": [{"sku": "AE1", "quantity": 7.0, "unit_price": 0.0}]}
    left = {i["order_number"]: i["status"] for i in lp.list_requests(data, "all")}
    assert left == {"AEE/ORD/1": "bought", "AEE/ORD/3": "open"}
    again = lp.save_entry(data, sheet, {**base, "request_id": rid}, today)       # double click / retry
    assert again["already"] and len(sheet.saved) == 1
    # the same form id with DIFFERENT items (another tab / changed after saving): refused, nothing sent
    n = len(sheet.calls)
    with pytest.raises(lp.RequestReused, match="already used"):
        lp.save_entry(data, sheet, {**base, "items": [{"sku": "AE1", "qty": 9, "unit_price": 0}], "request_id": rid}, today)
    assert len(sheet.calls) == n
    [e] = lp.recent_entries(data)
    assert (e["status"], e["first_row"], e["party"]) == ("sent", 24000, "GRAND EXPORT")

    # same party + invoice already in In/Out: asked first, saved only when confirmed
    sheet.dup = True
    rid2 = str(uuid.uuid4())
    b2 = {**base, "invoice_no": "GE-1940", "items": [{"sku": "AE3", "qty": 1, "unit_price": 50}], "request_id": rid2}
    assert lp.save_entry(data, sheet, b2, today)["status"] == "duplicate_invoice"
    assert lp.save_entry(data, sheet, {**b2, "confirm_duplicate": True}, today)["status"] == "ok"

    # Google not reachable: kept as failed, a retry saves it once
    from app.local_purchase_sheet import LocalPurchaseSheetError
    sheet.dup, sheet.fail = False, LocalPurchaseSheetError("timeout")
    rid3 = str(uuid.uuid4())
    b3 = {**base, "invoice_no": "X-1", "items": [{"sku": "AE2", "qty": 1, "unit_price": 5}], "request_id": rid3}
    with pytest.raises(d.DashboardError, match="press Save again"):
        lp.save_entry(data, sheet, b3, today)
    assert lp.recent_entries(data)[0]["status"] == "failed"
    sheet.fail = None
    # after a failed save the items were CHANGED: not sent under the old id (if the first try reached the sheet, the
    # script would answer with THAT save and the platform would record the changed items)
    n = len(sheet.calls)
    with pytest.raises(lp.RequestReused, match="did not finish"):
        lp.save_entry(data, sheet, {**b3, "items": [{"sku": "AE2", "qty": 2, "unit_price": 5}]}, today)
    assert len(sheet.calls) == n
    assert lp.save_entry(data, sheet, b3, today)["status"] == "ok"                 # the same purchase: saved once


class FakePickSheet:
    def __init__(self, clients=None, new=True):
        self.saved, self.calls, self.fail, self.clients, self.new = {}, [], None, clients, new

    def options(self):
        return {"customer_reqs": ["REGULAR", "URGENT"], "clients": self.clients, "k_checked": self.new}

    def save_picklist(self, request_id, picklist, check_only=False):
        self.calls.append((request_id, picklist, check_only))
        if self.fail:
            raise self.fail
        if check_only:
            return {"status": "ok", "check_only": True, "first_row": 30000, "rows": len(picklist["items"])}
        if request_id not in self.saved:
            self.saved[request_id] = {"status": "ok", "first_row": 30000 + 10 * len(self.saved), "rows": len(picklist["items"])}
        return self.saved[request_id]


def test_save_picklist_repeated_sku_and_unknown(data):
    import uuid
    from app import picklist_save as ps
    ps.clear_options_cache()
    sheet = FakePickSheet()
    rows = ORDERS["rows"] + [ol("AEE/ORD/6", "2026-11-22", "SIX LTD", "PO-6666", "AE3", 20, 100),
                             ol("AEE/ORD/6", "2026-11-22", "SIX LTD", "PO-6666", "AE3", 15, 90),
                             ol("AEE/ORD/6", "2026-11-22", "SIX LTD", "PO-6666", "X", 2, 50)]
    d.sync_order_log(data, answer={**ORDERS, "rows": rows})
    lines = d.picklist(data, "AEE/ORD/6")["lines"]
    r1, r2 = [ln["sheet_row"] for ln in lines if ln["sku"] == "AE3"]
    xrow = next(ln["sheet_row"] for ln in lines if ln["sku"] == "X")
    assert next(ln for ln in lines if ln["sku"] == "X")["known"] is False
    base = {"order_number": "AEE/ORD/6", "date": "2026-11-23", "request_id": str(uuid.uuid4())}
    with pytest.raises(d.DashboardError, match="not in the ITEM LIST"):      # "X" never goes into In/Out
        ps.save(data, sheet, {**base, "items": [{"sku": "X", "qty": 2, "row": xrow}]}, date(2026, 11, 23))
    with pytest.raises(d.DashboardError, match="twice for the same order row"):
        ps.save(data, sheet, {**base, "items": [{"sku": "AE3", "qty": 1, "row": r1}, {"sku": "AE3", "qty": 1, "row": r1}]},
                date(2026, 11, 23))
    with pytest.raises(d.DashboardError, match="not in order"):              # a row of another SKU
        ps.save(data, sheet, {**base, "items": [{"sku": "AE1", "qty": 1, "row": r1}]}, date(2026, 11, 23))
    assert sheet.calls == []
    # both rows of AE3: two Out rows, each at its own order price; 20 + 15 = 35 > stock 30: both over stock
    r = ps.save(data, sheet, {**base, "items": [{"sku": "AE3", "qty": 20, "row": r1}, {"sku": "AE3", "qty": 15, "row": r2}]},
                date(2026, 11, 23))
    assert r["status"] == "ok" and r["picklist"]["over_stock"] is True
    assert sheet.calls[-1][1]["items"] == [{"sku": "AE3", "quantity": 20.0, "unit_price": 100.0},
                                           {"sku": "AE3", "quantity": 15.0, "unit_price": 90.0}]
    assert [it["over"] for it in r["picklist"]["items"]] == [True, True]


def test_save_picklist(data):
    import uuid
    from app import picklist_save as ps
    ps.clear_options_cache()
    sheet = FakePickSheet()
    today = date(2026, 11, 23)
    base = {"order_number": "aee/ord/1", "customer_req": "REGULAR", "transport": "VRL Logistics", "city": "Jaipur",
            "manual_transport": "", "message": "Pack well", "date": "2026-11-23",
            "items": [{"sku": "AE1", "qty": 5, "remark": "urgent", "order_qty": 2}]}
    rid = str(uuid.uuid4())
    for bad, msg in [({"order_number": "AEE/ORD/99"}, "not in Order_Log"), ({"items": [{"sku": "AE3", "qty": 1}]}, "not in order"),
                     ({"items": [{"sku": "AE1", "qty": 0}]}, "more than 0"), ({"date": "2026-11-24"}, "today"),
                     ({"items": [{"sku": "AE1", "qty": 1}, {"sku": "AE1", "qty": 1}]}, "twice for the same order row")]:
        with pytest.raises(d.DashboardError, match=msg):
            ps.save(data, sheet, {**base, **bad, "request_id": rid}, today)
    assert sheet.calls == []
    assert ps.save(data, sheet, {**base, "request_id": rid, "check_only": True}, today)["check_only"]
    assert sheet.saved == {}

    r = ps.save(data, sheet, {**base, "request_id": rid}, today)      # 5 more than the stock (4): allowed
    p = r["picklist"]
    assert (r["status"], p["first_row"], p["over_stock"], p["order_number"]) == ("ok", 30000, True, "AEE/ORD/1")
    sent = sheet.calls[-1][1]
    assert sent == {"client": "BIG CUSTOMER LTD", "po_number": "PO-77", "date": "2026-11-23",
                    "items": [{"sku": "AE1", "quantity": 5.0, "unit_price": 10.0}]}      # price from the order
    it = p["items"][0]
    assert (it["remark"], it["order_qty"], it["stock"], it["over"]) == ("urgent", "2", "4", True)
    assert ps.save(data, sheet, {**base, "request_id": rid}, today)["already"]          # double click: once
    assert len(sheet.saved) == 1

    # the same item of the same order again soon after: asked first
    rid2 = str(uuid.uuid4())
    again = ps.save(data, sheet, {**base, "request_id": rid2}, today)
    assert again["status"] == "recent_save" and again["skus"] == ["AE1"]
    assert ps.save(data, sheet, {**base, "request_id": rid2, "confirm_recent": True}, today)["status"] == "ok"

    # transport memory per customer (Pvt Ltd / LTD is the same customer)
    s = ps.suggestions(data, "Big Customer Pvt Ltd")
    assert (s["last"]["transport"], s["last"]["city"]) == ("VRL Logistics", "Jaipur") and s["transports"] == ["VRL Logistics"]
    assert ps.suggestions(data, "OTHER CO")["last"] is None
    # shown with the order, and on the dashboard
    assert len(d.picklist(data, "AEE/ORD/1")["saved"]) == 2
    alerts = ps.over_stock_alerts(data)
    assert alerts and alerts[0]["sku"] == "AE1" and alerts[0]["stock_then"] == 4
    assert "pick_alerts" in d.overview(data, today=TODAY)

    # Google not reachable: failed, a retry saves once
    from app.local_purchase_sheet import LocalPurchaseSheetError
    sheet.fail = LocalPurchaseSheetError("timeout")
    rid3 = str(uuid.uuid4())
    b3 = {**base, "order_number": "AEE/ORD/2", "items": [{"sku": "AE3", "qty": 1}], "request_id": rid3}
    with pytest.raises(d.DashboardError, match="press Save again"):
        ps.save(data, sheet, b3, today)
    sheet.fail = None
    r3 = ps.save(data, sheet, b3, today)
    assert r3["status"] == "ok" and r3["picklist"]["over_stock"] is False and sheet.calls[-1][1]["po_number"] == "4500123"


def test_whatsapp_group_codes_from_invite_links(monkeypatch):
    """WA_OFFICE_GROUP_LINK / WA_GODOWN_GROUP_LINK: only the invite code is used; a missing or odd link = no group."""
    from types import SimpleNamespace
    import app.config
    from app.api import _wa_groups
    monkeypatch.setattr(app.config, "get_settings", lambda: SimpleNamespace(
        wa_office_group_link="https://chat.whatsapp.com/TestGroupCode0000000001", wa_godown_group_link="not a link"))
    assert _wa_groups() == {"office": "TestGroupCode0000000001"}
    monkeypatch.setattr(app.config, "get_settings", lambda: SimpleNamespace(wa_office_group_link=None, wa_godown_group_link=None))
    assert _wa_groups() == {}


def test_local_purchases_list(data):
    """All local purchases from In/Out, one entry per party + invoice + date; returns, opening stock and
    transfers are not purchases. Rows the platform wrote are marked "saved here"."""
    import uuid
    from app import local_purchase as lp
    d.sync_moves(data, manual=MANUAL + [m("AE3", "In", "22/11/2026", "1", "INTERNAL TRANSFER", "For VPR"),
                                       m("AE2", "In", "22/11/2026", "3", "STOCK CORRECTION")], imported=IMPORT)
    got = lp.purchases(data, days=None)
    by = {(g["party"], g["invoice"]): g for g in got}
    tayal = by[("TAYAL BROTHERS", "")]
    assert [i["sku"] for i in tayal["items"]] == ["AE1", "AE2"] and tayal["value"] == 600 and tayal["need_invoice"]
    assert by[("ANAND MOTOR HOUSE", "NEED INVOICE")]["need_invoice"]
    assert not by[("ANAND MOTOR HOUSE", "AMH/26-27/77")]["need_invoice"] and not by[("SUPREME", "SUP/9")]["need_invoice"]
    parties = {g["party"] for g in got}
    assert not parties & {"BIG CUSTOMER LTD", "INTERNAL TRANSFER", "STOCK CORRECTION", ""}
    newest_row = [max(i["row"] for i in g["items"]) for g in got]
    assert newest_row == sorted(newest_row, reverse=True)            # the latest entered first (not by invoice date)
    assert not tayal["saved_here"]
    first = tayal["items"][0]["row"]
    data.execute("""INSERT INTO local_purchase_entries (request_id, status, party, invoice_no, invoice_date, items, first_row, rows)
                    VALUES (%s, 'sent', 'TAYAL BROTHERS', 'NEED INVOICE', '2026-11-20', '[]', %s, 2)""", (str(uuid.uuid4()), first))
    data.commit()
    assert {(g["party"], g["invoice"]): g for g in lp.purchases(data, days=None)}[("TAYAL BROTHERS", "")]["saved_here"]
    assert [g["party"] for g in lp.purchases(data, "ae3 supreme", days=None)] == ["SUPREME"]      # search: every word


def test_picklist_client_must_be_in_column_k_list(data):
    """Column K of In/Out only takes its dropdown's names ("NISHTHA EARTHMOVERS" in Order_Log, "... LLP" in the
    list). Not in the list: nothing reaches the sheet, a close name is suggested; the approved name is remembered."""
    import uuid
    from app import picklist_save as ps
    ps.clear_options_cache()
    sheet = FakePickSheet(clients=["BIG CUSTOMER LIMITED", "OTHER CO"])
    today = date(2026, 11, 23)
    base = {"order_number": "AEE/ORD/1", "customer_req": "REGULAR", "transport": "", "city": "", "manual_transport": "",
            "message": "", "date": "2026-11-23", "items": [{"sku": "AE1", "qty": 1}]}
    assert ps.client_for(data, "BIG CUSTOMER LTD", sheet.clients) == {"name": "BIG CUSTOMER LIMITED", "how": "close"}
    r = ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4())}, today)
    assert r["status"] == "client_not_in_list" and r["suggest"]["name"] == "BIG CUSTOMER LIMITED" and sheet.calls == []
    bad = ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4()), "sheet_client": "MADE UP NAME"}, today)
    assert bad["status"] == "client_not_in_list" and sheet.calls == []     # a name not in the list is never sent
    ok = ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4()), "sheet_client": "big customer limited"}, today)
    assert ok["status"] == "ok" and sheet.calls[-1][1]["client"] == "BIG CUSTOMER LIMITED"   # the list's spelling
    assert ok["picklist"]["sheet_client"] == "BIG CUSTOMER LIMITED"
    assert ps.client_for(data, "Big Customer Pvt Ltd", sheet.clients)["how"] == "remembered"
    assert ps.client_for(data, "OTHER CO", sheet.clients) == {"name": "OTHER CO", "how": "same"}
    assert ps.client_for(data, "NOBODY", sheet.clients) == {"name": None, "how": None}
    assert ps.client_for(data, "ANY", None) == {"name": "ANY", "how": "same"}             # K takes any name


def test_picklist_save_through_the_web_request_keeps_the_chosen_client(data, monkeypatch):
    """Through POST /picklist/save (the page's way, not save() directly): the "Client name in In/Out" the user picked
    reaches the sheet. Before, the request model dropped sheet_client / force_client and the Order_Log name was used."""
    import uuid
    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from app import api, picklist_save as ps, picklist_sheet
    ps.clear_options_cache()
    sheet = FakePickSheet(clients=["BIG CUSTOMER LIMITED", "OTHER CO"])

    @contextmanager
    def conn():
        yield data
    monkeypatch.setattr(api, "connect", conn)
    monkeypatch.setattr(picklist_sheet, "get_picklist_sheet", lambda: sheet)
    monkeypatch.setattr(api, "_refresh_after_save", lambda: None)
    body = {"order_number": "AEE/ORD/1", "date": date.today().isoformat(), "items": [{"sku": "AE1", "qty": 1}],
            "request_id": str(uuid.uuid4()), "sheet_client": "big customer limited"}
    r = TestClient(api.app).post("/picklist/save", json=body)
    assert r.status_code == 200 and r.json()["status"] == "ok", r.text
    assert sheet.calls[-1][1]["client"] == "BIG CUSTOMER LIMITED"
    # the same form id with OTHER items: 409 request_reused, nothing sent
    n = len(sheet.calls)
    r2 = TestClient(api.app).post("/picklist/save", json={**body, "items": [{"sku": "AE1", "qty": 3}]})
    assert r2.status_code == 409 and r2.json()["detail"]["code"] == "request_reused" and len(sheet.calls) == n


def test_picklist_changed_retry_after_a_failed_save(data):
    """A failed save whose answer may be lost: the same id with CHANGED items is refused (the script would answer with
    the first save); a new id is asked about the items of that unfinished save. A refusal of the client name wrote
    nothing: a changed retry is allowed."""
    import uuid
    from app import picklist_save as ps
    from app.local_purchase_sheet import LocalPurchaseSheetError
    ps.clear_options_cache()
    sheet = FakePickSheet()
    today = date(2026, 11, 23)
    base = {"order_number": "AEE/ORD/1", "date": "2026-11-23", "items": [{"sku": "AE1", "qty": 2}]}
    rid = str(uuid.uuid4())
    sheet.fail = LocalPurchaseSheetError("timeout")
    with pytest.raises(d.DashboardError, match="press Save again"):
        ps.save(data, sheet, {**base, "request_id": rid}, today)
    sheet.fail = None
    n = len(sheet.calls)
    with pytest.raises(ps.RequestReused, match="did not finish"):
        ps.save(data, sheet, {**base, "items": [{"sku": "AE1", "qty": 3}], "request_id": rid}, today)
    assert len(sheet.calls) == n
    maybe = ps.save(data, sheet, {**base, "items": [{"sku": "AE1", "qty": 3}], "request_id": str(uuid.uuid4())}, today)
    assert maybe["status"] == "recent_save" and maybe["maybe"] is True and len(sheet.calls) == n
    assert ps.save(data, sheet, {**base, "request_id": rid}, today)["status"] == "ok"           # the same picklist: fine
    # the script refused the client name (nothing written): another name under the same id is allowed
    ps.clear_options_cache()
    sheet2 = FakePickSheet(clients=["BIG CUSTOMER LIMITED"])
    rid2 = str(uuid.uuid4())
    b2 = {**base, "order_number": "AEE/ORD/2", "items": [{"sku": "AE3", "qty": 1}], "request_id": rid2}
    data.execute("""INSERT INTO picklists (order_number, customer, po_number, customer_req, transport, city, manual_transport,
                    message, pick_date, items, over_stock, sheet_client, request_id, status, attempts, error)
                    VALUES ('AEE/ORD/2', 'X', 'P', '', '', '', '', '', '2026-11-23', '[]', false, 'OLD NAME', %s, 'failed', 1,
                    '"OLD NAME" is not in the Client list of column K')""", (rid2,))
    data.commit()
    r = ps.save(data, sheet2, {**b2, "sheet_client": "BIG CUSTOMER LIMITED", "client_confirmed": True}, today)
    assert r["status"] != "request_reused" and not isinstance(r, Exception)


def test_old_scripts_are_refused(data, monkeypatch):
    """An old PicklistApi / LocalPurchaseApi (not checking column K) could leave half-written rows: never used."""
    import uuid
    from app import picklist_save as ps, local_purchase as lp
    monkeypatch.setattr(ps, "_old_script_allowed", lambda: False)   # whatever the real .env says
    ps.clear_options_cache()
    sheet = FakePickSheet(new=False)
    base = {"order_number": "AEE/ORD/1", "customer_req": "REGULAR", "date": "2026-11-23", "items": [{"sku": "AE1", "qty": 1}]}
    with pytest.raises(d.DashboardError, match="must be updated"):
        ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4())}, date(2026, 11, 23))
    assert sheet.calls == []
    lp.clear_parties_cache()
    lps = FakeLPSheet(new=False)
    with pytest.raises(d.DashboardError, match="must be updated"):
        lp.save_entry(data, lps, {"request_id": str(uuid.uuid4()), "party": "GRAND EXPORT", "invoice_no": "X", "invoice_date": "2026-11-23",
                                  "items": [{"sku": "AE1", "qty": 1, "unit_price": 1}]}, date(2026, 11, 23))
    assert lps.calls == []
    lp.clear_parties_cache(); ps.clear_options_cache()


def test_picklist_k_name_of_another_client_needs_confirming(data):
    """2026-12-10: the page still showed the LAST order's client while the new one loaded, and 788 (GRN) was written
    as PRA INDIA. A K name that is not the order's client is refused unless the page says the user confirmed it;
    the same client spelled differently ("Big Customer Pvt. Ltd.") is fine."""
    import uuid
    from app import picklist_save as ps
    ps.clear_options_cache()
    sheet = FakePickSheet()
    base = {"order_number": "AEE/ORD/1", "customer_req": "REGULAR", "date": "2026-11-23", "items": [{"sku": "AE1", "qty": 1}]}
    with pytest.raises(d.DashboardError, match="this order's client is"):
        ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4()), "sheet_client": "PRA INDIA PVT LTD"}, date(2026, 11, 23))
    assert sheet.calls == []                                  # nothing reached the sheet
    ok = ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4()), "sheet_client": "Big Customer Pvt. Ltd."}, date(2026, 11, 23))
    assert ok["status"] == "ok"
    ok2 = ps.save(data, sheet, {**base, "items": [{"sku": "AE2", "qty": 1}], "request_id": str(uuid.uuid4()),
                                "sheet_client": "PRA INDIA PVT LTD", "client_confirmed": True}, date(2026, 11, 23))
    assert ok2["status"] == "ok" and ok2["picklist"]["sheet_client"] == "PRA INDIA PVT LTD"
    ps.clear_options_cache()


def test_old_picklist_script_allowed_by_the_user(data, monkeypatch):
    """PICKLIST_ALLOW_OLD_SCRIPT=yes: the user allows the old script for now; the typed K name is sent as it is."""
    import uuid
    from app import picklist_save as ps
    ps.clear_options_cache()
    monkeypatch.setattr(ps, "_old_script_allowed", lambda: True)
    sheet = FakePickSheet(new=False)
    base = {"order_number": "AEE/ORD/1", "customer_req": "REGULAR", "date": "2026-11-23", "items": [{"sku": "AE1", "qty": 1}],
            "sheet_client": "BIG CUSTOMER LTD (K NAME)", "client_confirmed": True}
    r = ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4())}, date(2026, 11, 23))
    assert r["status"] == "ok" and sheet.calls[-1][1]["client"] == "BIG CUSTOMER LTD (K NAME)"
    ps.clear_options_cache()


def test_learned_k_list_with_the_old_script(data, monkeypatch):
    """Old script: column K's list is learned from the sheet's refusal and checked BEFORE saving next time."""
    import uuid
    from app import picklist_save as ps
    from app.local_purchase_sheet import LocalPurchaseSheetError
    msg = ("The data you entered in cell K23619 violates the data validation rules set on this cell. Please enter one of the "
           "following values: AEE, AVTAR SINGH COMPANY, BIG CUSTOMER LIMITED, GRAND EXPORT, Luoyang Haiqi Technology Co., Ltd, "
           "SHARMA &amp; SONS, ZETA LTD..")
    got = ps.parse_refusal(msg)
    assert got == ["AEE", "AVTAR SINGH COMPANY", "BIG CUSTOMER LIMITED", "GRAND EXPORT", "Luoyang Haiqi Technology Co., Ltd",
                   "SHARMA & SONS", "ZETA LTD."]
    assert ps.parse_refusal("Could not reach the sheet: timeout") is None
    ps.clear_options_cache()
    monkeypatch.setattr(ps, "_old_script_allowed", lambda: True)
    sheet = FakePickSheet(new=False)
    base = {"order_number": "AEE/ORD/1", "customer_req": "REGULAR", "date": "2026-11-23", "items": [{"sku": "AE1", "qty": 1}]}
    today = date(2026, 11, 23)
    # 1st save: the sheet refuses the name -> the list is learned, the message says to check the rows
    sheet.fail = LocalPurchaseSheetError(msg)
    with pytest.raises(d.DashboardError, match="PART of these rows"):
        ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4())}, today)
    assert ps.known_k_list(data)[1] == "AVTAR SINGH COMPANY"
    sheet.fail = None
    # 2nd save: checked before writing: nothing reaches the sheet, the closest name is suggested
    calls = len(sheet.calls)
    r = ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4())}, today)
    assert r["status"] == "client_not_in_list" and r["learned"] and r["suggest"]["name"] == "BIG CUSTOMER LIMITED"
    assert len(sheet.calls) == calls
    # the listed name saves; a new name only when the user says it was just added to the dropdown. The refused save may
    # have written PART of its rows (old script): the same items are asked about first ("maybe")
    ask = ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4()), "sheet_client": "BIG CUSTOMER LIMITED"}, today)
    assert ask["status"] == "recent_save" and ask["maybe"] is True
    assert ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4()), "sheet_client": "BIG CUSTOMER LIMITED",
                                 "confirm_recent": True}, today)["status"] == "ok"
    assert ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4()), "sheet_client": "NEW PARTY"}, today)["status"] == "client_not_in_list"
    r2 = ps.save(data, sheet, {**base, "request_id": str(uuid.uuid4()), "sheet_client": "NEW PARTY", "force_client": True, "client_confirmed": True,
                               "confirm_recent": True}, today)
    assert r2["status"] == "ok" and sheet.calls[-1][1]["client"] == "NEW PARTY"
    ps.clear_options_cache()


def test_purchase_reload_reads_in_out_now(data, monkeypatch):
    """Local Purchase "Reload": In/Out + IMPORT IN are read from the sheet at once (before, Reload only re-read the
    platform's 10-minute copy); a second press within 20 seconds does not read the sheet again."""
    import contextlib

    import app.db
    from fastapi.testclient import TestClient

    from app import api
    calls = []
    real = d.sync_moves
    monkeypatch.setattr(app.db, "connect", lambda: contextlib.nullcontext(data))
    monkeypatch.setattr(d, "sync_moves", lambda conn: calls.append(1) or real(conn, manual=MANUAL, imported=IMPORT))
    data.execute("UPDATE sync_status SET last_ok_at = now() - interval '5 minutes' WHERE name = 'moves'")
    data.commit()
    c = TestClient(api.app)
    r = c.post("/purchase/reload")
    assert r.status_code == 200 and calls == [1] and r.json()["rows"] > 0 and r.json()["last_ok_at"]
    r2 = c.post("/purchase/reload").json()
    assert calls == [1] and r2["skipped"] is True and r2["last_ok_at"]
    # the sheet can't be read: a clear error, nothing else changes
    data.execute("UPDATE sync_status SET last_ok_at = now() - interval '5 minutes' WHERE name = 'moves'")
    data.commit()
    monkeypatch.setattr(d, "sync_moves", lambda conn: (_ for _ in ()).throw(RuntimeError("Google did not answer")))
    r3 = c.post("/purchase/reload")
    assert r3.status_code == 502 and "Google did not answer" in r3.json()["detail"]


def test_kit_child_rows_are_not_sent_to_the_client(db):
    """A kit made for a client: its child items go Out with "BOM" (and often the client's name in K). They are not a
    delivery of those items to the client: an order for the same child SKU stays pending."""
    manual = [MH, m("AE1", "Out", "10/11/2026", "2", "PLR Projects Pvt Ltd", "BOM"),
              m("AE1", "Out", "10/11/2026", "1", "PLR Projects Pvt Ltd", "REVERSE BOM")]
    d.sync_moves(db, manual=manual, imported=IMPORT)
    d.sync_order_log(db, answer={"header": OL_HEAD, "first_row": 2,
                                 "rows": [ol("AEE/ORD/643", "2026-11-05", "PLR Projects Pvt Ltd", "75", "AE1", 2)]})
    assert d._order_lines(db)[0]["sent"] == 0


def test_local_purchase_saved_here_survives_rows_moving(data):
    """A purchase saved today with an older invoice date is listed first (latest entered). "Saved here" follows the
    party + invoice + SKU when rows above it were deleted in the sheet (its row number changed); a stale row number
    never marks another party's purchase."""
    import json
    import uuid
    from app import local_purchase as lp
    manual = [MH, m("AE1", "In", "30/11/2026", "5", "RR ENTERPRISES", "1438"),
              m("AE2", "In", "27/11/2026", "3", "LVS PARTS LLP", "LPL/26-27/2698"),
              m("AE3", "In", "01/12/2026", "2", "HEAVY EARTHMOVERS", "NEED INVOICE"),
              m("AE1", "In", "28/11/2026", "20", "ASI GLOBAL ENGINEERING PVT LTD", "ASI//26-27/1126")]
    d.sync_moves(data, manual=manual, imported=IMPORT)
    rows = {r["party"]: r["sheet_row"] for r in data.execute("SELECT party, sheet_row FROM stock_moves WHERE source = 'manual'").fetchall()}
    for party, inv, sku, first in [("LVS PARTS LLP", "LPL/26-27/2698", "AE2", rows["HEAVY EARTHMOVERS"]),   # saved 1 row lower: rows moved
                                   ("ASI GLOBAL ENGINEERING PVT LTD", "ASI//26-27/1126", "AE1", rows["ASI GLOBAL ENGINEERING PVT LTD"])]:
        data.execute("""INSERT INTO local_purchase_entries (request_id, status, party, invoice_no, invoice_date, items, first_row, rows)
                        VALUES (%s, 'sent', %s, %s, '2026-11-27', %s, %s, 1)""",
                     (str(uuid.uuid4()), party, inv, json.dumps([{"sku": sku, "qty": "1"}]), first))
    data.commit()
    got = lp.purchases(data, days=None)
    assert got[0]["party"] == "ASI GLOBAL ENGINEERING PVT LTD"                      # entered last, invoice 28/11
    by = {g["party"]: g["saved_here"] for g in got}
    assert by["LVS PARTS LLP"] and by["ASI GLOBAL ENGINEERING PVT LTD"]
    assert not by["HEAVY EARTHMOVERS"] and not by["RR ENTERPRISES"]                # LVS's old row number: another party
    # saved as NEED INVOICE, the invoice no. then typed by hand in the sheet, and the row moved: still "saved here"
    data.execute("""INSERT INTO local_purchase_entries (request_id, status, party, invoice_no, invoice_date, items, first_row, rows)
                    VALUES (%s, 'sent', 'RR ENTERPRISES', 'NEED INVOICE', '2026-11-30', %s, 999, 1)""",
                 (str(uuid.uuid4()), json.dumps([{"sku": "AE1", "qty": "5"}])))
    data.commit()
    assert {g["party"]: g["saved_here"] for g in lp.purchases(data, days=None)}["RR ENTERPRISES"]
    # ... but a real invoice saved here never marks the same party's OTHER bill of that day (DI/574 saved, DI/556 typed)
    d.sync_moves(data, manual=manual + [m("AE2", "In", "27/11/2026", "1", "LVS PARTS LLP", "LPL/OTHER")], imported=IMPORT)
    by = {g["invoice"]: g["saved_here"] for g in lp.purchases(data, days=None) if g["party"] == "LVS PARTS LLP"}
    assert by == {"LPL/26-27/2698": True, "LPL/OTHER": False}


def test_each_dispatch_of_an_item_is_listed(data):
    """An item sent in parts (3 on 05/11, 2 on 06/11): every dispatch with its date and qty, not only the last date."""
    ln = next(l for l in d.picklist(data, "AEE/ORD/1")["lines"] if l["sku"] == "AE1")
    assert ln["sent"] == 5 and ln["last_sent"] == "2026-11-06"
    assert ln["sends"] == [{"date": "2026-11-05", "qty": 3}, {"date": "2026-11-06", "qty": 2}]
    o = next(o for o in d.pending_orders(data, TODAY) if o["order_number"] == "AEE/ORD/1")
    assert next(l for l in o["lines"] if l["sku"] == "AE1")["sends"] == ln["sends"]
