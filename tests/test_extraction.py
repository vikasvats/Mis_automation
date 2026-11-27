"""Invoice extraction tests with a fake Claude client (no real API calls)."""

import json
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app import api, extraction
from app.extraction import (OUTPUT_SCHEMA, ExtractionError, InvoiceExtraction, LineItem, _amount_check,
                            detect_media_type, match_extraction, parse_extraction)

PDF = b"%PDF-1.7\n fake pdf"
PNG = b"\x89PNG\r\n\x1a\n fake png"

GOOD = {
    "document_type": "invoice", "company_name": "Shree Spares Pvt Ltd", "buyer_name": "AEE",
    "invoice_number": "INV-2026-0042", "invoice_date": "12/11/2026", "currency": "INR", "total_amount": 1770.0,
    "line_items": [
        {"part_number": "140-30-16220", "description": "O Ring", "quantity": 2, "unit": "Nos", "rate": 250.0, "amount": 500.0},
        {"part_number": "9J5A98", "description": "Spring", "quantity": 1, "unit": "Nos", "rate": 1000.0, "amount": 1000.0},
        {"part_number": None, "description": "Bearing", "quantity": 3, "unit": None, "rate": 90.0, "amount": 100.0},
        {"part_number": "ZZZ-404", "description": "Mystery part", "quantity": 1, "unit": None, "rate": None, "amount": None},
    ],
    "warnings": [],
}


def fake_response(payload, stop_reason="end_turn"):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason, _request_id="req_test",
        usage=SimpleNamespace(input_tokens=1, output_tokens=1),
    )


class FakeClient:
    def __init__(self, response):
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))
        self._response = response

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self._response


# --- file type --------------------------------------------------------------

def test_detect_media_type_by_content_not_name():
    assert detect_media_type("scan.png", "image/png", PDF) == "application/pdf"
    assert detect_media_type("x.bin", None, PNG) == "image/png"
    assert detect_media_type("photo.JPG", None, b"???") == "image/jpeg"
    with pytest.raises(ExtractionError) as e:
        detect_media_type("letter.docx", "application/msword", b"PK\x03\x04")
    assert e.value.status_code == 415


# --- JSON validation ---------------------------------------------------------

def test_parse_valid_json():
    r = parse_extraction(json.dumps(GOOD))
    assert r.invoice_number == "INV-2026-0042" and r.company_name == "Shree Spares Pvt Ltd"
    assert r.line_items[0].part_number == "140-30-16220" and r.line_items[0].quantity == 2


@pytest.mark.parametrize("bad", [None, "", "not json", json.dumps({"line_items": []}),
                                 json.dumps({**GOOD, "line_items": [{"part_number": 5}]})])
def test_parse_invalid_json_fails_gracefully(bad):
    with pytest.raises(ExtractionError, match="AI"):
        parse_extraction(bad)


def test_schema_matches_pydantic_model():
    assert set(OUTPUT_SCHEMA["required"]) == set(InvoiceExtraction.model_fields)
    assert set(OUTPUT_SCHEMA["properties"]["line_items"]["items"]["required"]) == set(LineItem.model_fields)


# --- Claude request ----------------------------------------------------------

def test_request_sent_to_claude(monkeypatch):
    fake = FakeClient(fake_response(GOOD))
    monkeypatch.setattr(extraction, "_client", lambda: fake)
    result = extraction.call_claude(PDF, "application/pdf")
    assert result.invoice_number == "INV-2026-0042"
    sent = fake.calls[0]
    assert sent["model"] == "claude-opus-5-5"
    assert sent["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in sent["betas"]
    assert sent["output_config"]["format"] == {"type": "json_schema", "schema": OUTPUT_SCHEMA}
    blocks = sent["messages"][0]["content"]
    assert blocks[0]["type"] == "document" and blocks[0]["source"]["media_type"] == "application/pdf"
    assert "\n" not in blocks[0]["source"]["data"]


def test_image_sent_as_image_block(monkeypatch):
    fake = FakeClient(fake_response(GOOD))
    monkeypatch.setattr(extraction, "_client", lambda: fake)
    extraction.call_claude(PNG, "image/png")
    assert fake.calls[0]["messages"][0]["content"][0]["type"] == "image"


@pytest.mark.parametrize("stop, words", [("refusal", "declined"), ("max_tokens", "too long")])
def test_bad_stop_reasons(monkeypatch, stop, words):
    monkeypatch.setattr(extraction, "_client", lambda: FakeClient(fake_response(GOOD, stop)))
    with pytest.raises(ExtractionError, match=words):
        extraction.call_claude(PDF, "application/pdf")


def test_missing_api_key_gives_clear_message(monkeypatch):
    seen = {}

    def no_key(**kwargs):
        seen.update(kwargs)
        raise extraction.anthropic.AnthropicError("no key")
    monkeypatch.setattr(extraction.anthropic, "Anthropic", no_key)
    with pytest.raises(ExtractionError, match="ANTHROPIC_API_KEY") as e:
        extraction._client()
    assert e.value.status_code == 503
    assert seen["timeout"] == extraction.AI_CALL_TIMEOUT_SECONDS   # a Claude call can never wait for ever


def test_gemini_retries_stop_at_the_total_time_limit(monkeypatch):
    """Busy errors are retried, but no new try starts once the total limit would be passed."""
    clock = {"t": 0.0}
    monkeypatch.setattr(extraction.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(extraction.time, "sleep", lambda s: clock.update(t=clock["t"] + s))

    class Busy(Exception):
        def __init__(self):
            self.code = 503

    class Errors:
        APIError = Busy

    calls = []

    class Models:
        def generate_content(self, **kw):
            calls.append(clock["t"])
            clock["t"] += 80          # each try takes 80 s before Google says "busy"
            raise Busy()

    class Client:
        models = Models()

    import httpx
    with pytest.raises(Busy):
        extraction._gemini_generate(Client(), "m", [], None, Errors, httpx)
    assert len(calls) == 2            # 1st at 0 s, 2nd at 85 s; a 3rd would end past 150 s, so it isn't started


def test_no_credentials_at_request_time_gives_clear_message(monkeypatch):
    class NoCreds(FakeClient):
        def _create(self, **kwargs):
            raise TypeError('"Could not resolve authentication method. Expected one of api_key, auth_token..."')
    monkeypatch.setattr(extraction, "_client", lambda: NoCreds(None))
    with pytest.raises(ExtractionError, match="ANTHROPIC_API_KEY") as e:
        extraction.call_claude(PDF, "application/pdf")
    assert e.value.status_code == 503


# --- Gemini request ----------------------------------------------------------

def gemini_response(payload, finish="STOP"):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(candidates=[SimpleNamespace(finish_reason=SimpleNamespace(value=finish))], text=text,
                           usage_metadata=None)


class FakeGemini:
    """error: raised on every call. errors: a list raised one per call, then the response."""
    def __init__(self, response=None, error=None, errors=()):
        self.calls, self._response, self._error, self._errors = [], response, error, list(errors)
        self.models = SimpleNamespace(generate_content=self._generate)

    def _generate(self, **kwargs):
        self.calls.append(kwargs)
        if self._error:
            raise self._error
        if self._errors:
            raise self._errors.pop(0)
        return self._response


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    waits = []
    monkeypatch.setattr(extraction.time, "sleep", waits.append)
    return waits


def gemini_error(code, message="error"):
    from google.genai import errors
    return errors.APIError(code, {"error": {"code": code, "message": message, "status": "X"}})


def test_request_sent_to_gemini(monkeypatch):
    fake = FakeGemini(gemini_response(GOOD))
    monkeypatch.setattr(extraction, "_gemini_client", lambda: fake)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    result = extraction.call_gemini(PNG, "image/png")
    assert result.invoice_number == "INV-2026-0042"
    sent = fake.calls[0]
    assert sent["model"] == extraction.GEMINI_DEFAULT_MODEL
    part = sent["contents"][0]
    assert part.inline_data.data == PNG and part.inline_data.mime_type == "image/png"
    cfg = sent["config"]
    assert cfg.response_mime_type == "application/json"
    assert "additionalProperties" not in json.dumps(cfg.response_json_schema)
    assert set(cfg.response_json_schema["required"]) == set(InvoiceExtraction.model_fields)
    assert not getattr(cfg, "tools", None)                    # reads the file only, no Google Search


def test_gemini_model_from_env(monkeypatch):
    fake = FakeGemini(gemini_response(GOOD))
    monkeypatch.setattr(extraction, "_gemini_client", lambda: fake)
    monkeypatch.setenv("GEMINI_MODEL", "models/gemini-flash-test")
    extraction.call_gemini(PDF, "application/pdf")
    assert fake.calls[0]["model"] == "gemini-flash-test"


@pytest.mark.parametrize("code, status, words, calls", [
    (429, 429, "limit", 1), (404, 503, "GEMINI_MODEL", 1), (403, 503, "GEMINI_API_KEY", 1),
    (501, 502, "501", 1), (503, 503, "busy right now .error 503.. It was tried 3 times", 3), (500, 503, "busy", 3)])
def test_gemini_errors_are_clear(monkeypatch, no_wait, code, status, words, calls):
    fake = FakeGemini(error=gemini_error(code))
    monkeypatch.setattr(extraction, "_gemini_client", lambda: fake)
    with pytest.raises(ExtractionError, match=words) as e:
        extraction.call_gemini(PDF, "application/pdf")
    assert e.value.status_code == status
    assert len(fake.calls) == calls                       # only "busy" errors are tried again
    assert no_wait == [5, 15][:calls - 1]


def test_gemini_busy_then_ok(monkeypatch, no_wait):
    fake = FakeGemini(gemini_response(GOOD), errors=[gemini_error(503), gemini_error(503)])
    monkeypatch.setattr(extraction, "_gemini_client", lambda: fake)
    assert extraction.call_gemini(PDF, "application/pdf").invoice_number == "INV-2026-0042"
    assert len(fake.calls) == 3 and no_wait == [5, 15]


def test_gemini_network_hiccup_is_retried(monkeypatch, no_wait):
    import httpx
    fake = FakeGemini(gemini_response(GOOD), errors=[httpx.ConnectError("down")])
    monkeypatch.setattr(extraction, "_gemini_client", lambda: fake)
    assert extraction.call_gemini(PDF, "application/pdf").invoice_number == "INV-2026-0042"
    assert len(fake.calls) == 2 and no_wait == [5]


def test_gemini_timeout_from_its_own_http_library_gives_a_clear_message(monkeypatch, no_wait):
    """google-genai uses "httpx2": its timeouts must be retried and end as a clear 504, never a 500 crash."""
    httpx2 = pytest.importorskip("httpx2")
    fake = FakeGemini(gemini_response(GOOD), errors=[httpx2.ReadTimeout("slow")] * 3)
    monkeypatch.setattr(extraction, "_gemini_client", lambda: fake)
    with pytest.raises(ExtractionError, match="did not answer in time") as e:
        extraction.call_gemini(PDF, "application/pdf")
    assert e.value.status_code == 504 and len(fake.calls) == 3
    # one slow answer, then OK: retried and read
    fake2 = FakeGemini(gemini_response(GOOD), errors=[httpx2.ReadTimeout("slow")])
    monkeypatch.setattr(extraction, "_gemini_client", lambda: fake2)
    assert extraction.call_gemini(PDF, "application/pdf").invoice_number == "INV-2026-0042"


@pytest.mark.parametrize("finish, words", [("SAFETY", "declined"), ("MAX_TOKENS", "too long")])
def test_gemini_bad_finish(monkeypatch, finish, words):
    monkeypatch.setattr(extraction, "_gemini_client", lambda: FakeGemini(gemini_response(GOOD, finish)))
    with pytest.raises(ExtractionError, match=words):
        extraction.call_gemini(PDF, "application/pdf")


def test_gemini_missing_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(ExtractionError, match="GEMINI_API_KEY") as e:
        extraction._gemini_client()
    assert e.value.status_code == 503


# --- who reads the file (INVOICE_READER) -------------------------------------

def test_ai_provider_choice(monkeypatch):
    for k in ("INVOICE_AI", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert extraction.ai_provider("claude") == "claude"
    assert extraction.ai_provider("auto") == "gemini"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert extraction.ai_provider("auto") == "claude"          # only a Claude key is set
    monkeypatch.setenv("GEMINI_API_KEY", "y")
    assert extraction.ai_provider("auto") == "gemini"
    monkeypatch.setenv("INVOICE_AI", "claude")
    assert extraction.ai_provider("auto") == "claude"


@pytest.fixture
def auto_mode(monkeypatch):
    monkeypatch.setenv("INVOICE_READER", "auto")
    monkeypatch.setenv("INVOICE_AI", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    fake = FakeGemini(gemini_response(GOOD))
    monkeypatch.setattr(extraction, "_gemini_client", lambda: fake)
    return fake


def test_auto_photo_goes_to_gemini(catalog, auto_mode):
    out = extraction.extract_invoice(catalog, PNG, "photo.png", "image/png")
    assert out["method"] == "gemini" and len(auto_mode.calls) == 1
    assert out["document"]["warnings"][0].startswith("Read by Gemini AI")


def test_auto_digital_pdf_stays_local(catalog, auto_mode, monkeypatch):
    from app import pdf_reader
    monkeypatch.setattr(pdf_reader, "read_pdf_invoice",
                        lambda conn, data: (InvoiceExtraction.model_validate(GOOD), {"method": "local_table"}))
    out = extraction.extract_invoice(catalog, PDF, "inv.pdf", "application/pdf")
    assert out["method"] == "local_table" and auto_mode.calls == []   # nothing sent to Google


def test_auto_scanned_pdf_goes_to_gemini(catalog, auto_mode, monkeypatch):
    from app import pdf_reader

    def scanned(conn, data):
        raise extraction.NoTextInPdf("This PDF has no readable text.", 422)
    monkeypatch.setattr(pdf_reader, "read_pdf_invoice", scanned)
    out = extraction.extract_invoice(catalog, PDF, "scan.pdf", "application/pdf")
    assert out["method"] == "gemini" and len(auto_mode.calls) == 1


def test_local_mode_never_calls_ai(catalog, monkeypatch):
    monkeypatch.setenv("INVOICE_READER", "local")
    monkeypatch.setattr(extraction, "_gemini_client", lambda: pytest.fail("Gemini must not be called"))
    with pytest.raises(ExtractionError, match="AEE Agent alone") as e:
        extraction.extract_invoice(catalog, PNG, "photo.png", "image/png")
    assert e.value.status_code == 415


def test_auto_digital_pdf_without_lines_goes_to_gemini(catalog, auto_mode, monkeypatch):
    from app import pdf_reader
    empty = InvoiceExtraction.model_validate({**GOOD, "line_items": []})
    monkeypatch.setattr(pdf_reader, "read_pdf_invoice",
                        lambda conn, data: (empty, {"method": "local_lines", "supplier_gstin": "27AABCU9603R1ZM"}))
    out = extraction.extract_invoice(catalog, PDF, "odd.pdf", "application/pdf")
    assert out["method"] == "gemini" and len(out["lines"]) == 4
    assert out["document"]["supplier_gstin"] == "27AABCU9603R1ZM"


def test_email_text_free_reader_first(catalog, auto_mode):
    out = extraction.extract_text(catalog, "Dear sir, our rates: 140-30-16220 O ring 2 nos @ 250")
    assert out["method"] == "local_text" and out["lines"][0]["status"] == "found"
    assert auto_mode.calls == []  # the free reader found the items: nothing sent to Google


def test_email_text_goes_to_gemini_only_when_free_reader_finds_nothing(catalog, auto_mode):
    out = extraction.extract_text(catalog, "Dear sir, kindly send your rates for the O ring we discussed on the phone")
    assert out["method"] == "gemini"
    sent = auto_mode.calls[0]["contents"]
    assert len(sent) == 1 and "<email>" in sent[0]


def test_the_caller_chooses_the_reader(catalog, auto_mode):
    """Supplier Hub Settings > Who Reads: free / gemini / both, whatever INVOICE_READER says."""
    nothing = "Dear sir, kindly send your rates for the O ring we discussed on the phone"
    assert extraction.extract_text(catalog, nothing, reader="free")["method"] == "local_text"
    assert auto_mode.calls == []  # free only: never Gemini
    assert extraction.extract_text(catalog, "Please quote 140-30-16220 qty 2", reader="gemini")["method"] == "gemini"
    assert extraction.extract_text(catalog, nothing, reader="both")["method"] == "gemini"
    with pytest.raises(ExtractionError, match="reader must be one of") as e:
        extraction.extract_text(catalog, nothing, reader="magic")
    assert e.value.status_code == 400


def test_gemini_chosen_without_a_key_is_explained(catalog, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("INVOICE_AI", "gemini")
    with pytest.raises(ExtractionError, match="key is missing"):  # "Gemini API key is missing ..."
        extraction.extract_invoice(catalog, PDF, "inv.pdf", "application/pdf", reader="gemini")


def test_email_text_without_any_key(catalog, monkeypatch):
    monkeypatch.setenv("INVOICE_READER", "auto")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(extraction, "_gemini_client", lambda: pytest.fail("no AI without a key"))
    out = extraction.extract_text(catalog, "Please quote 140-30-16220 qty 2")
    assert out["method"] == "local_text" and out["lines"][0]["invoice"]["quantity"] == 2
    none = extraction.extract_text(catalog, "Thank you for your mail, we will revert soon.")
    assert none["lines"] == [] and any("No item lines" in w for w in none["document"]["warnings"])
    with pytest.raises(ExtractionError, match="empty"):
        extraction.extract_text(catalog, "  ")


def test_scan_without_key_explains_clearly(catalog, monkeypatch):
    monkeypatch.setenv("INVOICE_READER", "auto")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ExtractionError, match="scanned PDF or a photo") as e:
        extraction.extract_invoice(catalog, PNG, "photo.png", "image/png")
    assert e.value.status_code == 415


def test_extract_text_endpoint(catalog, test_db_url, auto_mode, monkeypatch):
    monkeypatch.setattr(api, "connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    r = TestClient(api.app).post("/documents/extract-text", json={"text": "Rates: 140-30-16220 2 nos @ 250"})
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["found"] == 1


def test_unknown_reader_mode(catalog, monkeypatch):
    monkeypatch.setenv("INVOICE_READER", "gemni")
    with pytest.raises(ExtractionError, match="INVOICE_READER"):
        extraction.extract_invoice(catalog, PDF, "inv.pdf", "application/pdf")


# --- checks ------------------------------------------------------------------

def test_amount_check():
    ok = LineItem(part_number="A", description=None, quantity=2, unit=None, rate=250, amount=500)
    bad = LineItem(part_number="A", description=None, quantity=3, unit=None, rate=90, amount=100)
    missing = LineItem(part_number="A", description=None, quantity=1, unit=None, rate=None, amount=None)
    assert _amount_check(ok) is None and _amount_check(missing) is None
    assert "270.00" in _amount_check(bad)


# --- matching with the database ---------------------------------------------

@pytest.fixture
def catalog(db):
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO products (part_number, part_number_norm, sku, description, row_hash) VALUES (%s,%s,%s,%s,'x')",
            [("140-30-16220", "1403016220", "AE3115", "O Ring"), ("9J5498.CTP", "9J5498CTP", "AE10849", "Spring"),
             ("06000-06005", "0600006005", "AE1924", "Bearing")],
        )
    db.commit()
    return db


def test_lines_are_matched_to_products(catalog):
    out = match_extraction(catalog, InvoiceExtraction.model_validate(GOOD))
    assert out["document"]["invoice_number"] == "INV-2026-0042"
    assert "line_items" not in out["document"]
    statuses = [line["status"] for line in out["lines"]]
    assert statuses == ["found", "did_you_mean", "did_you_mean", "not_found"]
    assert out["lines"][0]["results"][0]["sku"] == "AE3115"
    assert out["lines"][0]["invoice"]["rate"] == 250.0
    assert out["lines"][2]["searched_by"] == "description"
    assert out["lines"][2]["check"] is not None  # 3 x 90 != 100
    assert out["summary"] == {"found": 1, "did_you_mean": 2, "not_found": 1}


def test_extract_endpoint_claude_mode(catalog, test_db_url, monkeypatch):
    monkeypatch.setenv("INVOICE_READER", "claude")
    monkeypatch.setattr(api, "connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    monkeypatch.setattr(extraction, "_client", lambda: FakeClient(fake_response(GOOD)))
    client = TestClient(api.app)
    r = client.post("/invoices/extract", files={"file": ("inv.pdf", PDF, "application/pdf")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["document"]["company_name"] == "Shree Spares Pvt Ltd"
    assert body["file"] == {"name": "inv.pdf", "type": "application/pdf"}
    bad = client.post("/invoices/extract", files={"file": ("a.docx", b"PK\x03\x04", "application/msword")})
    assert bad.status_code == 415 and "PDF, an image" in bad.json()["detail"]
    broken = client.post("/invoices/extract", files={"file": ("a.xlsx", b"PK\x03\x04", "application/vnd.ms-excel")})
    assert broken.status_code == 422 and "could not be opened" in broken.json()["detail"]
    empty = client.post("/invoices/extract", files={"file": ("e.pdf", b"", "application/pdf")})
    assert empty.status_code == 400
