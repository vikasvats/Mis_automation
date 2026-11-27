"""Part number finder: memory of approvals, Gemini + Google Search (faked), product-list check."""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import api, part_lookup
from app.extraction import ExtractionError

GEMINI_JSON = {"items": [
    {"index": 1, "suggestions": [
        {"part_number": "140-30-16220", "brand": "Komatsu", "kind": "OEM", "confidence": "high",
         "why": "Listed for this machine", "source_url": "https://example.com/a"},
        {"part_number": "X", "brand": "?", "kind": "OEM", "confidence": "low", "why": "too short", "source_url": ""}]},
    {"index": 2, "suggestions": []},
]}


class FakeGemini:
    def __init__(self, payload):
        self.calls = []
        self.models = SimpleNamespace(generate_content=self._gen)
        self.payload = payload

    def _gen(self, **kw):
        self.calls.append(kw)
        web = SimpleNamespace(uri="https://example.com/a", title="Parts page", domain="example.com")
        meta = SimpleNamespace(grounding_chunks=[SimpleNamespace(web=web)])
        return SimpleNamespace(candidates=[SimpleNamespace(grounding_metadata=meta)],
                               text="```json\n" + json.dumps(self.payload) + "\n```")


@pytest.fixture
def catalog(db):
    with db.cursor() as cur:
        cur.execute("INSERT INTO products (part_number, part_number_norm, sku, description, row_hash) "
                    "VALUES ('140-30-16220', '1403016220', 'AE3115', 'O Ring', 'x')")
        cur.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) VALUES "
                    "('336/F1467', '336F1467', 'AE5162', 'Carrier Roller/Upper Roller', "
                    "'{\"MODEL\": \"JS-345\", \"MAKE\": \"BERCO\"}', 'x'), "
                    "('JS-345.Track Roller.IMP', 'JS345TRACKROLLERIMP', 'AE2187', 'Track Roller', "
                    "'{\"MODEL\": \"JS-345\", \"MAKE\": \"IMP\"}', 'x'), "
                    "('JS-345.Sprocket.Berco', 'JS345SPROCKETBERCO', 'AE2278', 'Sprocket', "
                    "'{\"MODEL\": \"JS-345/JS-380\", \"MAKE\": \"BERCO\"}', 'x')")
        cur.execute("DELETE FROM part_lookups")
    db.commit()
    return db


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("INVOICE_READER", "auto")
    monkeypatch.setenv("INVOICE_AI", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    fake = FakeGemini(GEMINI_JSON)
    monkeypatch.setattr(part_lookup, "_gemini_client", lambda: fake)
    return fake


def test_query_key():
    assert part_lookup.query_key("1 JCB345 CARRIER ROLLER ASSY 24 NOS.") == "jcb345 carrier roller assy"
    assert part_lookup.query_key("2. JCB345 carrier-roller assy") == "jcb345 carrier roller assy"  # serial ignored
    assert part_lookup.query_key("320D bucket tooth") == "320d bucket tooth"


def test_whole_words_only():
    assert part_lookup._has_word("ROLLER", "CARRIER ROLLERS") and part_lookup._has_word("ROLLERS", "TOP ROLLER")
    assert not part_lookup._has_word("TOP", "STOPPER") and not part_lookup._has_word("BOSS", "BO RING")


def test_email_words_are_not_used_for_matching(catalog, gemini):
    """An item without a machine model takes the model from the subject, but not the subject's words."""
    out = part_lookup.catalog_candidates(catalog, "SPROCKET", context="RFQ JCB345 carrier roller and track roller")
    assert [s["part_number"] for s in out] == ["JS-345.Sprocket.Berco"]


def test_gemini_suggestions_are_checked_against_products(catalog, gemini):
    out = part_lookup.suggest(catalog, [{"description": "PC200 O ring for boom", "quantity": 2},
                                        {"description": "JCB385 TOP ROLLER", "quantity": 12}], context="from the email")
    first = out[0]["suggestions"]
    assert [s["part_number"] for s in first] == ["140-30-16220"]  # the made-up "X" is dropped
    assert first[0]["from"] == "gemini" and first[0]["source_url"] == "https://example.com/a"
    assert first[0]["match"]["status"] == "found" and first[0]["match"]["sku"] == "AE3115"
    assert out[0]["sources"][0]["url"] == "https://example.com/a"
    assert out[1]["suggestions"] == []  # Gemini found nothing: no guess
    call = gemini.calls[0]
    assert call["config"].tools[0].google_search is not None  # Google Search is switched on
    assert "PC200 O ring for boom" in call["contents"][0] and "is NOT a part" in call["contents"][0]


def test_approved_part_number_is_remembered(catalog, gemini):
    part_lookup.approve(catalog, "JCB345 CARRIER ROLLER ASSY 24 NOS.", "140-30-16220", "JCB", "https://example.com/a")
    out = part_lookup.suggest(catalog, [{"description": "JCB345 Carrier Roller Assy"}])
    assert out[0]["suggestions"][0]["from"] == "memory"
    assert out[0]["suggestions"][0]["part_number"] == "140-30-16220"
    assert gemini.calls == []  # answered from memory: no Gemini call
    again = part_lookup.approve(catalog, "jcb345 carrier roller assy", "140-30-16220")
    assert again["times_approved"] == 2


def test_found_in_your_product_list_first(catalog, gemini):
    """THR-02874: JCB345 is written JS-345 in the product list."""
    out = part_lookup.suggest(catalog, [{"description": "JCB345 CARRIER ROLLER ASSY", "quantity": 24},
                                        {"description": "JCB345 SPROCKET", "quantity": 12}])
    roller, sprocket = out[0]["suggestions"], out[1]["suggestions"]
    assert [(s["part_number"], s["from"]) for s in roller] == [("336/F1467", "catalog")]  # not the track roller
    assert roller[0]["match"]["sku"] == "AE5162" and roller[0]["confidence"] == "high"
    assert sprocket[0]["part_number"] == "JS-345.Sprocket.Berco" and sprocket[0]["match"]["status"] == "found"
    assert gemini.calls == []  # free: no Google search needed


def test_google_failure_keeps_what_was_found(catalog, monkeypatch, gemini):
    def quota(*a, **k):
        raise part_lookup.ExtractionError("Gemini limit reached", 429)
    monkeypatch.setattr(part_lookup, "ask_gemini", quota)
    out = part_lookup.suggest(catalog, [{"description": "JCB345 SPROCKET"}, {"description": "JCB385 TOP ROLLER"}])
    assert out[0]["suggestions"][0]["part_number"] == "JS-345.Sprocket.Berco"
    assert out[1]["suggestions"] == [] and "Google search failed" in out[1]["error"]
    with pytest.raises(part_lookup.ExtractionError, match="limit"):  # nothing found at all: the error is shown
        part_lookup.suggest(catalog, [{"description": "JCB385 TOP ROLLER"}])


def test_needs_a_key_when_nothing_is_remembered(catalog, monkeypatch):
    monkeypatch.setenv("INVOICE_READER", "auto")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ExtractionError, match="needs a Gemini key"):
        part_lookup.suggest(catalog, [{"description": "JCB385 TOP ROLLER"}])
    # what is in your product list is still found without any key
    out = part_lookup.suggest(catalog, [{"description": "JCB345 SPROCKET"}, {"description": "JCB385 TOP ROLLER"}])
    assert out[0]["suggestions"][0]["part_number"] == "JS-345.Sprocket.Berco" and "needs a Gemini key" in out[1]["error"]


def test_endpoints(catalog, gemini, test_db_url, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row

    monkeypatch.setattr(api, "connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    client = TestClient(api.app)
    r = client.post("/parts/suggest", json={"items": [{"description": "PC200 O ring", "quantity": 2}]})
    assert r.status_code == 200, r.text
    assert r.json()["items"][0]["suggestions"][0]["part_number"] == "140-30-16220"
    r = client.post("/parts/approve", json={"description": "PC200 O ring", "part_number": "140-30-16220"})
    assert r.status_code == 200 and r.json()["times_approved"] == 1
