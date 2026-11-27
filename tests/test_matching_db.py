"""Matching against a real PostgreSQL test database (skipped if not running)."""

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app import api
from app.config import Settings
from app.matching import match_part

PRODUCTS = [
    # part_number, norm, description, active
    ("AB-1234", "AB1234", "Hex bolt M8x40", True),
    ("AB-1235", "AB1235", "Hex bolt M8x50", True),
    ("CD-0100", "CD0100", "Copper cable 3 core 2.5mm", True),
    ("XY-9999", "XY9999", "Old discontinued part", False),
    ("Q0I", "Q0I", "Thing A", True),
    ("QO1", "QO1", "Thing B", True),
]


@pytest.fixture
def products(db):
    with db.cursor() as cur:
        cur.executemany(
            """INSERT INTO products (part_number, part_number_norm, description, sku, unit, row_hash, is_active)
               VALUES (%s, %s, %s, 'SKU-' || %s, 'PCS', 'x', %s)""",
            [(pn, norm, desc, norm, active) for pn, norm, desc, active in PRODUCTS],
        )
    db.commit()
    return db


def add_correction(db, client_id, typed_norm, part_norm, times):
    db.execute(
        "INSERT INTO corrections (client_id, typed_value_norm, confirmed_part_number, times_confirmed) VALUES (%s,%s,%s,%s)",
        (client_id, typed_norm, part_norm, times),
    )
    db.commit()


def norms(result):
    return [c.part_number_norm for c in result.candidates]


# --- statuses ----------------------------------------------------------------

def test_exact(products):
    r = match_part(products, "ab 1234")
    assert r.status == "exact"
    assert r.match.part_number_norm == "AB1234" and r.match.score == 1.0
    assert r.match.sku == "SKU-AB1234"


def test_auto_fill_on_o_zero_confusion(products):
    r = match_part(products, "CD-O1OO")
    assert r.status == "auto_fill"
    assert r.match.part_number_norm == "CD0100"
    assert r.typed_norm == "CDO1OO"  # stored-key normalization did NOT fold O->0


def test_suggest_returns_top_candidates_with_scores(products):
    r = match_part(products, "AB-1236")
    assert r.status == "suggest"
    assert r.match is None
    assert set(norms(r)[:2]) == {"AB1234", "AB1235"}
    assert len(r.candidates) <= 3
    assert all(0.6 <= c.score < 0.97 for c in r.candidates)


def test_not_found(products):
    r = match_part(products, "ZZ-777")
    assert r.status == "not_found"
    assert r.candidates == []


def test_inactive_products_are_never_matched(products):
    r = match_part(products, "XY-9999")
    assert r.status == "not_found"
    assert "XY9999" not in norms(r)


def test_ambiguous_confusables_are_suggested_not_auto_filled(products):
    r = match_part(products, "Q01")  # folds to the same as both Q0I and QO1
    assert r.status == "suggest"
    assert set(norms(r)[:2]) == {"Q0I", "QO1"}


# --- description -------------------------------------------------------------

def test_description_only(products):
    r = match_part(products, None, "hex bolt m8x40")
    assert r.status == "suggest"
    assert r.candidates[0].part_number_norm == "AB1234"
    assert r.candidates[0].source == "description"


def test_description_rescues_unknown_part_number(products):
    r = match_part(products, "ZZ1", "copper cable 3 core")
    assert r.status == "suggest"
    assert r.candidates[0].part_number_norm == "CD0100"


# --- corrections -------------------------------------------------------------

def test_correction_below_threshold_is_top_suggestion(products):
    add_correction(products, 7, "CLIENTX1", "AB1235", times=1)
    r = match_part(products, "client-x1", client_id=7)
    assert r.status == "suggest"
    assert r.candidates[0].part_number_norm == "AB1235"
    assert r.candidates[0].source == "correction" and r.candidates[0].times_confirmed == 1


def test_correction_at_threshold_is_auto_applied(products):
    add_correction(products, 7, "CLIENTX1", "AB1235", times=3)
    r = match_part(products, "client-x1", client_id=7)
    assert r.status == "auto_fill"
    assert r.match.part_number_norm == "AB1235" and r.match.source == "correction"


def test_correction_is_per_client(products):
    add_correction(products, 7, "CLIENTX1", "AB1235", times=3)
    assert match_part(products, "client-x1", client_id=8).status == "not_found"
    assert match_part(products, "client-x1").status == "not_found"


def test_correction_beats_exact_match(products):
    add_correction(products, 7, "AB1234", "AB1235", times=1)
    r = match_part(products, "AB1234", client_id=7)
    assert r.status == "suggest"
    assert norms(r)[:2] == ["AB1235", "AB1234"]


def test_correction_to_inactive_product_is_ignored(products):
    add_correction(products, 7, "OLD1", "XY9999", times=5)
    assert match_part(products, "OLD1", client_id=7).status == "not_found"


# --- configuration -----------------------------------------------------------

def test_thresholds_are_configurable(products):
    strict = Settings(match_auto_fill_threshold=1.0)
    assert match_part(products, "CD-O1OO", settings=strict).status == "suggest"
    loose = Settings(match_suggest_threshold=0.95, match_auto_fill_threshold=0.98)
    assert match_part(products, "AB-1236", settings=loose).status == "not_found"


def test_needs_part_number_or_description(products):
    with pytest.raises(ValueError):
        match_part(products, "  ", None)


# --- API ---------------------------------------------------------------------

def test_match_endpoint(products, test_db_url, monkeypatch):
    monkeypatch.setattr(api, "connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    client = TestClient(api.app)
    body = client.post("/match", json={"part_number": "AB-1236"}).json()
    assert body["status"] == "suggest"
    assert {"part_number", "sku", "unit", "score", "source"} <= body["candidates"][0].keys()
    assert client.post("/match", json={}).status_code == 422
