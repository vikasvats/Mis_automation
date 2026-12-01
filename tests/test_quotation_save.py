"""Quotations step 1: numbers AEE/Q/<FY>/001 given at SAVE (the first to save gets the lower number, never twice),
drafts changed in place, the register finds part numbers inside quotations, client terms / part no. remembered."""
import threading
import uuid
from datetime import date

import psycopg
import pytest
from psycopg.rows import dict_row

from app import quotation as qt
from tests.test_dashboard import data  # noqa: F401  (MANUAL + IMPORT + ORDERS, products AE1 / AE2 / AE3)

STAFF = {"username": "ramesh", "role": "staff"}
OTHER = {"username": "suresh", "role": "staff"}
ADMIN = {"username": "boss", "role": "admin"}


def body(**kw):
    b = {"request_id": str(uuid.uuid4()), "party": "TAYAL BROTHERS", "quote_date": date.today().isoformat(),
         "pay_terms": "30 Days", "lines": [{"sku": "ae1", "qty": "2", "rate": "1,250", "client_part": "CLI-77"},
                                           {"sku": "AE2", "qty": 5, "rate": ""}]}
    b.update(kw)
    return b


def test_fy_and_number():
    assert qt.fy_of(date(2026, 12, 1)) == "26-27" and qt.fy_of(date(2027, 3, 31)) == "26-27" and qt.fy_of(date(2027, 4, 1)) == "27-28"
    assert qt.quote_no("26-27", 1) == "AEE/Q/26-27/001" and qt.quote_no("26-27", 1234) == "AEE/Q/26-27/1234"


def test_save_numbers_and_totals(data):
    fy = qt.fy_of(date.today())
    assert qt.next_number(data) == f"AEE/Q/{fy}/001"
    a = qt.save(data, body(), STAFF)["quotation"]
    assert a["quote_no"] == f"AEE/Q/{fy}/001" and a["status"] == "draft" and a["created_by"] == "ramesh"
    assert [(ln["sku"], ln["qty"], ln["rate"], ln["client_part"]) for ln in a["lines"]] == [("AE1", 2, 1250, "CLI-77"), ("AE2", 5, None, "")]
    assert a["subtotal"] == 2500 and a["total"] == 2950                       # + GST 18 %
    b = qt.save(data, body(gst_on=False, disc_pct="10", freight="100"), STAFF)["quotation"]
    assert b["quote_no"] == f"AEE/Q/{fy}/002" and b["total"] == 2350             # 2500 - 10 % + 100
    again = qt.save(data, {**body(), "request_id": a and data.execute("SELECT request_id FROM quotations WHERE id = %s",
                                                                       (a["id"],)).fetchone()["request_id"]}, STAFF)
    assert again["already"] and again["quotation"]["quote_no"] == a["quote_no"]   # a retry never makes a second one
    assert qt.next_number(data) == f"AEE/Q/{fy}/003"


def test_change_a_draft_keeps_its_number(data):
    a = qt.save(data, body(), STAFF)["quotation"]
    ch = qt.save(data, {**body(), "id": a["id"], "lines": [{"sku": "AE3", "qty": 1, "rate": 10}]}, STAFF)["quotation"]
    assert ch["quote_no"] == a["quote_no"] and [ln["sku"] for ln in ch["lines"]] == ["AE3"]
    assert [e["action"] for e in ch["events"]] == ["created", "changed"]
    with pytest.raises(qt.QuoteError, match="only they or an admin"):
        qt.save(data, {**body(), "id": a["id"]}, OTHER)
    qt.save(data, {**body(), "id": a["id"]}, ADMIN)


def test_checks(data):
    for b, msg in ((body(party=" "), "Choose the client"), (body(lines=[]), "at least one item"),
                   (body(lines=[{"sku": "NOPE", "qty": 1}]), "not in the item list"),
                   (body(lines=[{"sku": "AE1", "qty": 0}]), "qty must be"), (body(lines=[{"sku": "AE1", "qty": 1, "rate": "x"}]), "not a number"),
                   (body(quote_date="2020-01-01"), "about today"), (body(request_id="x"), "request id")):
        with pytest.raises(qt.QuoteError, match=msg):
            qt.save(data, b, STAFF)
    assert data.execute("SELECT count(*) AS n FROM quotations").fetchone()["n"] == 0
    assert data.execute("SELECT count(*) AS n FROM quote_counters").fetchone()["n"] == 0      # a refused save uses no number


def test_register_and_memory(data):
    a = qt.save(data, body(ref="IND-55"), STAFF)["quotation"]
    qt.save(data, body(party="ANAND MOTOR HOUSE", lines=[{"sku": "AE3", "qty": 1, "rate": 5}]), STAFF)
    r = qt.register(data, "cli 77")["quotations"]                           # the client's part no., spaces / dashes ignored
    assert [x["quote_no"] for x in r] == [a["quote_no"]] and r[0]["hits"][0]["sku"] == "AE1"
    assert [x["party"] for x in qt.register(data, "anand")["quotations"]] == ["ANAND MOTOR HOUSE"]
    assert len(qt.register(data)["quotations"]) == 2 and qt.register(data, "IND-55")["quotations"][0]["id"] == a["id"]
    m = qt.party_info(data, "tayal brothers", ["AE1", "AE2"])
    assert m["terms"]["pay_terms"] == "30 Days" and m["client_parts"] == {"AE1": "CLI-77"}


def test_two_saves_at_the_same_time_get_different_numbers(data, test_db_url):
    """Two people press Save together: each gets its own number, never the same one."""
    out, errs = [], []

    def one():
        try:
            with psycopg.connect(test_db_url, row_factory=dict_row) as c:
                out.append(qt.save(c, body(), STAFF)["quotation"]["quote_no"])
        except Exception as e:   # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=one) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errs and len(out) == 6 and len(set(out)) == 6
    fy = qt.fy_of(date.today())
    assert sorted(out) == [f"AEE/Q/{fy}/{n:03d}" for n in range(1, 7)]


def test_backdated_quote_takes_this_years_series(data):
    """A quotation dated in the previous financial year still gets this year's series (the save day): the old sheet's
    AEE/Q/25-26/1 ... numbers are never reused."""
    from datetime import timedelta
    old_day = date.today() - timedelta(days=300)
    q = qt.save(data, body(quote_date=old_day.isoformat()), STAFF)["quotation"]
    assert q["quote_no"] == f"AEE/Q/{qt.fy_of(date.today())}/001" and q["quote_date"] == old_day.isoformat()


def test_same_form_in_two_tabs_is_refused_not_merged(data):
    b = body()
    first = qt.save(data, b, STAFF)["quotation"]
    with pytest.raises(qt.QuoteError) as e:                 # the second tab, other items, same request id
        qt.save(data, {**b, "lines": [{"sku": "AE3", "qty": 4, "rate": 1}]}, STAFF)
    assert e.value.status_code == 409 and e.value.code == "request_reused" and first["quote_no"] in str(e.value)
    assert qt.save(data, b, STAFF)["already"]                # a plain retry of the same form is still fine
