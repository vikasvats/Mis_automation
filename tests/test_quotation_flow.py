"""Quotations step 2: draft -> pending (Send for approval) -> approved (admin; below cost needs a note) -> sent;
Return for changes -> draft; the PDF (DRAFT mark until approved)."""
import uuid
from datetime import date

import pytest

from app import quotation as qt
from tests.test_dashboard import data  # noqa: F401  (In/Out: TAYAL BROTHERS bought AE1 at 100, AE2 at 50)

STAFF = {"username": "ramesh", "role": "staff"}
OTHER = {"username": "suresh", "role": "staff"}
ADMIN = {"username": "boss", "role": "admin"}


def make(db, lines=None, who=STAFF):
    b = {"request_id": str(uuid.uuid4()), "party": "BIG CUSTOMER LTD", "quote_date": date.today().isoformat(),
         "lines": lines or [{"sku": "AE1", "qty": 2, "rate": 150}, {"sku": "AE2", "qty": 1, "rate": 80}]}
    return qt.save(db, b, who)["quotation"]


def test_the_flow(data):
    q = make(data)
    p = qt.submit(data, q["id"], STAFF)["quotation"]
    assert p["status"] == "pending" and p["submitted_by"] == "ramesh" and qt.waiting_count(data) == 1
    with pytest.raises(qt.QuoteError, match="can't be changed"):                       # locked while waiting
        qt.save(data, {"id": q["id"], "request_id": str(uuid.uuid4()), "party": "X", "lines": [{"sku": "AE1", "qty": 1}]}, STAFF)
    with pytest.raises(qt.QuoteError, match="Only an admin"):
        qt.approve(data, q["id"], STAFF)
    a = qt.approve(data, q["id"], ADMIN)["quotation"]
    assert a["status"] == "approved" and a["approved_by"] == "boss" and qt.waiting_count(data) == 0
    with pytest.raises(qt.QuoteError, match="Sent how"):
        qt.mark_sent(data, q["id"], STAFF, "pigeon")
    with pytest.raises(qt.QuoteError, match="does not look right"):
        qt.mark_sent(data, q["id"], STAFF, "email", email="nope")
    s = qt.mark_sent(data, q["id"], STAFF, "whatsapp", phone="98110 12345")["quotation"]
    assert s["status"] == "sent" and s["sent_via"] == "whatsapp" and s["client_phone"] == "98110 12345"
    assert qt.party_info(data, "big customer ltd")["terms"]["phone"] == "98110 12345"   # remembered for next time
    assert [e["action"] for e in qt.get(data, q["id"])["events"]] == ["created", "sent for approval", "approved", "sent to client"]


def test_return_and_rules(data):
    q = make(data)
    with pytest.raises(qt.QuoteError, match="must be approved"):
        qt.mark_sent(data, q["id"], STAFF, "email")
    with pytest.raises(qt.QuoteError, match="only they or an admin"):
        qt.submit(data, q["id"], OTHER)
    qt.submit(data, q["id"], STAFF)
    with pytest.raises(qt.QuoteError, match="what should be changed"):
        qt.return_draft(data, q["id"], ADMIN, " ")
    r = qt.return_draft(data, q["id"], ADMIN, "rate of AE2 too low")["quotation"]
    assert r["status"] == "draft" and r["returned_note"] == "rate of AE2 too low"
    no_rate = make(data, [{"sku": "AE1", "qty": 1, "rate": ""}, {"sku": "AE2", "qty": 1, "rate": 5}])
    with pytest.raises(qt.QuoteError, match="rate of line 1"):
        qt.submit(data, no_rate["id"], STAFF)


def test_below_cost_needs_a_note(data):
    q = make(data, [{"sku": "AE1", "qty": 1, "rate": 90}])          # bought at 100
    qt.submit(data, q["id"], STAFF)
    assert qt.below_cost(data, q["id"]) == [{"line_no": 1, "sku": "AE1", "rate": 90, "cost": 100}]
    with pytest.raises(qt.QuoteError) as e:
        qt.approve(data, q["id"], ADMIN)
    assert e.value.code == "below_cost" and "AE1 at 90 (cost 100)" in str(e.value)
    a = qt.approve(data, q["id"], ADMIN, "old stock, clearing")["quotation"]
    assert a["status"] == "approved" and a["approval_note"] == "old stock, clearing"


def test_pdf(data):
    q = make(data)
    raw, name = qt.pdf(data, q["id"])
    assert raw[:5] == b"%PDF-" and name == q["quote_no"].replace("/", "-") + ".pdf" and len(raw) > 1500
    assert qt._money(137000) == "1,37,000.00" and qt._money(1234567.5) == "12,34,567.50" and qt._money(99) == "99.00"


def test_expired(data):
    q = make(data)
    qt.submit(data, q["id"], STAFF)
    qt.approve(data, q["id"], ADMIN)
    data.execute("UPDATE quotations SET valid_until = current_date - 1 WHERE id = %s", (q["id"],))
    data.commit()
    assert qt.get(data, q["id"])["expired"] and not make(data)["expired"]


def test_client_part_numbers_are_found_again(data):
    make(data, [{"sku": "AE1", "qty": 1, "rate": 150, "client_part": "6Y-1234"}])
    got = qt.client_part_skus(data, "big customer ltd", ["6y 1234", "nothing", ""])
    assert got == {"6y 1234": {"sku": "AE1", "this_client": True}}
    assert qt.client_part_skus(data, "OTHER LTD", ["6Y1234"]) == {"6Y1234": {"sku": "AE1", "this_client": False}}
    b = {"request_id": str(uuid.uuid4()), "party": "OTHER LTD", "quote_date": date.today().isoformat(),
         "lines": [{"sku": "AE2", "qty": 1, "rate": 80, "client_part": "6Y-1234"}]}
    qt.save(data, b, STAFF)
    assert qt.client_part_skus(data, "OTHER LTD", ["6Y1234"])["6Y1234"] == {"sku": "AE2", "this_client": True}
    assert qt.client_part_skus(data, "THIRD LTD", ["6Y1234"]) == {}           # two SKUs: not guessed
