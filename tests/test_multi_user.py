"""Several people / tabs at once: a reused form is never mistaken for a retry; one product import at a time."""
import uuid
from decimal import Decimal

import psycopg
import pytest

from app import imports, orders
from app.imports import ImportError_
from app.orders import OrderError
from app.sheet_import import IMPORT_LOCK_ID, SheetFormatError, run_import
from tests.test_import_db import HEAD, SETTINGS
from tests.test_imports import OPTS, FakeForm, entry, products as import_products  # noqa: F401
from tests.test_orders import CLIENTS, FakeSheet, order, products as order_products  # noqa: F401


def test_same_form_id_with_different_order_is_refused_not_answered_with_the_other(db, order_products):
    sheet = FakeSheet()
    rid = uuid.uuid4()
    first = orders.create_and_send(db, sheet, order(order_products, request_id=rid), CLIENTS)
    assert first["status"] == "sent"
    # the very same order again (double click / retry): same answer, nothing new
    again = orders.create_and_send(db, sheet, order(order_products, request_id=rid), CLIENTS)
    assert again["id"] == first["id"] and sheet.calls == 1
    # a second tab reused the id for ANOTHER order: refused, nothing punched, never "Punched as <first>"
    other = order(order_products, request_id=rid, po_number="OTHER-PO-9")
    with pytest.raises(OrderError) as exc:
        orders.create_and_send(db, sheet, other, CLIENTS)
    assert exc.value.status_code == 409 and exc.value.code == "request_reused" and first["order_number"] in str(exc.value)
    assert sheet.calls == 1 and db.execute("SELECT count(*) AS n FROM orders").fetchone()["n"] == 1
    # a changed quantity counts as a different order too
    changed = order(order_products, request_id=rid)
    changed["lines"][0]["received_qty"] = Decimal("6")
    with pytest.raises(OrderError, match="already used"):
        orders.create_and_send(db, sheet, changed, CLIENTS)


def test_same_import_form_id_with_different_invoice_is_refused(db, import_products):
    form = FakeForm()
    rid = uuid.uuid4()
    first = imports.create_and_send(db, form, entry(import_products, request_id=rid), OPTS)
    assert imports.create_and_send(db, form, entry(import_products, request_id=rid), OPTS)["id"] == first["id"]
    with pytest.raises(ImportError_) as exc:
        imports.create_and_send(db, form, entry(import_products, request_id=rid, invoice_no="OTHER-INV"), OPTS)
    assert exc.value.code == "request_reused" and form.calls == 1


def test_only_one_product_import_at_a_time(db, test_db_url):
    other = psycopg.connect(test_db_url, autocommit=True)
    try:
        other.execute("SELECT pg_advisory_lock(%s)", (IMPORT_LOCK_ID,))       # someone else is importing
        rows = [HEAD, ["AE1", "A1", "One", "Nos", "BH"]]
        with pytest.raises(SheetFormatError, match="Another product import is running"):
            run_import(db, rows, settings=SETTINGS)
        other.execute("SELECT pg_advisory_unlock(%s)", (IMPORT_LOCK_ID,))
        assert run_import(db, rows, settings=SETTINGS)["inserted"] == 1
        # the lock is released afterwards: a second import works too
        assert run_import(db, rows, settings=SETTINGS)["skipped"] == 1
    finally:
        other.close()
