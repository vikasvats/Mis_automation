"""'no SKU' lines (the user's rule 2026-12-02): every row the client asked for stays on the quotation, with or without a
product of ours; when the product is added to the item list later it is found by the client part no. and linked with
ONE click (never by itself). Only SKU / our part no. / make are filled in: the client part no., description, qty and
rate stay as the client got them. The PDF in the layout of the user's sample (logo, SKU Code empty, 0.00 for no rate)."""
import uuid
from datetime import date

import pytest

from app import quotation as qt
from tests.test_dashboard import data  # noqa: F401
from tests.test_quotation_flow import ADMIN, OTHER, STAFF

NOSKU = {"sku": "", "client_part": "1453-0989", "description": "STAINER", "qty": 1, "rate": ""}


def make(db, lines):
    b = {"request_id": str(uuid.uuid4()), "party": "MEGHA ENGINEERING", "quote_date": date.today().isoformat(), "lines": lines}
    return qt.save(db, b, STAFF)["quotation"]


def add_product(db, sku, part):
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
               "VALUES (%s, %s, %s, 'Strainer', '{\"MAKE\": \"GEN\"}', 'x')", (part, part.replace("-", ""), sku))
    db.commit()


def test_no_sku_lines_are_kept(data):
    q = make(data, [NOSKU, {"sku": "AE1", "qty": 2, "rate": 150}])
    first = q["lines"][0]
    assert (first["sku"], first["client_part"], first["description"], first["make"], first["rate"]) == ("", "1453-0989", "STAINER", "", None)
    assert q["total"] == 354                                       # 300 + 18% GST; the no-SKU line adds 0
    assert q["lines"][1]["description"] == "Thing"                 # our line: the item list's description
    kept = make(data, [{"sku": "AE1", "qty": 1, "rate": 5, "description": "STAINER"}])["lines"][0]   # linked on screen, saved
    assert kept["description"] == "STAINER"
    with pytest.raises(qt.QuoteError, match="no client part no. and no description"):
        make(data, [{"sku": "", "qty": 1}])
    with pytest.raises(qt.QuoteError, match="NOPE is not in the item list"):
        make(data, [{"sku": "NOPE", "qty": 1}])
    # sent for approval: our lines need a rate, a no-SKU line may stay at 0.00 ...
    assert qt.submit(data, q["id"], STAFF)["quotation"]["status"] == "pending"
    # ... but not a quotation without any rate
    only = make(data, [NOSKU])
    with pytest.raises(qt.QuoteError, match="No line has a rate"):
        qt.submit(data, only["id"], STAFF)
    # the approve tick (price list) skips lines with no SKU
    r = qt.approve(data, q["id"], ADMIN, to_price_list=True)
    assert r["price_list"]["saved"] == 1


def test_product_added_later_is_offered_then_linked(data):
    q = make(data, [NOSKU, {"sku": "AE1", "qty": 2, "rate": 150}])
    assert qt.link_candidates(data, "MEGHA ENGINEERING", ["1453-0989"]) == {}     # not in the item list yet
    assert not qt.register(data)["quotations"][0]["linkable"]
    add_product(data, "AE13001", "14530989")
    c = qt.link_candidates(data, "MEGHA ENGINEERING", ["1453-0989", "12"])          # spaces / dashes don't count; too short: never
    assert c == {"1453-0989": [{"sku": "AE13001", "part_number": "14530989", "description": "Strainer", "make": "GEN", "via": "part no."}]}
    assert qt.register(data)["quotations"][0]["linkable"]                             # the Register shows it
    # nothing changed by itself: the line still has no SKU
    assert qt.get(data, q["id"])["lines"][0]["sku"] == ""
    # a draft is linked on screen and saved; the server refuses
    with pytest.raises(qt.QuoteError, match="is a draft"):
        qt.link_lines(data, q["id"], STAFF, [{"line_no": 1, "sku": "AE13001"}])
    qt.submit(data, q["id"], STAFF)
    qt.approve(data, q["id"], ADMIN)
    qt.mark_sent(data, q["id"], STAFF, "whatsapp")
    with pytest.raises(qt.QuoteError, match="only they or an admin"):
        qt.link_lines(data, q["id"], OTHER, [{"line_no": 1, "sku": "AE13001"}])
    with pytest.raises(qt.QuoteError, match="already has our product AE1"):
        qt.link_lines(data, q["id"], STAFF, [{"line_no": 2, "sku": "AE13001"}])
    r = qt.link_lines(data, q["id"], STAFF, [{"line_no": 1, "sku": "ae13001"}])
    ln = r["quotation"]["lines"][0]
    assert (ln["sku"], ln["part_number"], ln["make"], ln["client_part"], ln["description"]) == ("AE13001", "14530989", "GEN", "1453-0989", "STAINER")
    assert r["quotation"]["status"] == "sent" and r["quotation"]["events"][-1]["action"] == "products linked"
    assert not qt.register(data)["quotations"][0]["linkable"]
    # remembered: this client's 1453-0989 is AE13001 next time (Multiple search finds it at once)
    assert qt.client_part_skus(data, "MEGHA ENGINEERING", ["14530989"]) == {"14530989": {"sku": "AE13001", "this_client": True}}


def test_old_quotations_are_not_linked(data):
    q = make(data, [NOSKU, {"sku": "AE1", "qty": 1, "rate": 150}])
    data.execute("UPDATE quotations SET status = 'old' WHERE id = %s", (q["id"],))
    data.commit()
    add_product(data, "AE13001", "14530989")
    assert not qt.register(data)["quotations"][0]["linkable"]
    with pytest.raises(qt.QuoteError, match="read-only"):
        qt.link_lines(data, q["id"], ADMIN, [{"line_no": 1, "sku": "AE13001"}])


def test_item_no_longer_in_the_list(data):
    data.execute("UPDATE products SET is_active = false WHERE sku = 'AE3'")
    data.commit()
    got = qt.suggest(data, "X", ["AE1", "AE3", "NOPE"])["items"]
    assert (got["AE1"]["in_list"], got["AE3"]["in_list"], got["NOPE"]["in_list"]) == (True, False, False)


def test_link_api_checks_its_input(data, monkeypatch, test_db_url):
    import psycopg
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row
    monkeypatch.setattr("app.api.connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    from app.api import app
    q = make(data, [NOSKU, {"sku": "AE1", "qty": 1, "rate": 150}])
    c = TestClient(app)
    assert c.post(f"/quotations/{q['id']}/link", json={"links": [{"line_no": "abc", "sku": "AE2"}]}).status_code == 422
    assert c.post(f"/quotations/{q['id']}/link", json={"links": [{"line_no": 1, "sku": "AE2"}]}).status_code == 409   # a draft


def test_pdf_sample_layout(data):
    q = make(data, [NOSKU, {"sku": "AE1", "qty": 2, "rate": 150, "delivery": "Ready"}])
    raw, _ = qt.pdf(data, q["id"])
    assert raw[:5] == b"%PDF-" and b"/Image" in raw                                 # the logo is in it
    assert qt.stock_text("Ready") == "Ready" and qt.stock_text("") == "Not Ready" and qt.stock_text("10 days") == "10 days"
    assert qt.PDF_HEADS == ("SI", "SKU Code", "Client Part No", "Description", "HSN", "QTY", "Client Make", "Stock", "Unit Price", "Amount")
