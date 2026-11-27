"""Invoice reading (PDF or image): free local reader, or AI (Gemini or Claude).

INVOICE_READER in .env chooses who reads an uploaded file:
  local  (default) free offline reader, digital PDFs only; nothing leaves this computer
  auto   digital PDFs -> free local reader; scans and photos -> the AI (INVOICE_AI: gemini or claude)
  gemini / claude   every file goes to that AI

The AI returns strict JSON (structured output), validated with Pydantic. Each extracted line is
then run through the normal product search so it gets the matching SKU / description / make /
location. The AI only reads and suggests. Nothing is saved or changed in the database.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from typing import Any, Literal

import anthropic
from pydantic import BaseModel, ValidationError

from app.search import bulk_search
from app.utils import normalize_part_number

log = logging.getLogger("extraction")

MODEL = os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")
EFFORT = os.getenv("ANTHROPIC_EFFORT", "medium")  # low | medium | high | xhigh | max
MAX_UPLOAD_BYTES = 20 * 1024 * 1024

PDF_TYPE = "application/pdf"
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
XLS_TYPE = "application/vnd.ms-excel"
CSV_TYPE = "text/csv"
SHEET_TYPES = (XLSX_TYPE, XLS_TYPE, CSV_TYPE)
EXTENSION_TYPES = {".pdf": PDF_TYPE, ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                   ".webp": "image/webp", ".gif": "image/gif",
                   ".xlsx": XLSX_TYPE, ".xlsm": XLSX_TYPE, ".xls": XLS_TYPE, ".csv": CSV_TYPE}


class ExtractionError(Exception):
    """Something went wrong; `status_code` says how the API should answer."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class NoTextInPdf(ExtractionError):
    """A scanned PDF: no text layer, so only an AI reader can read it."""


# --------------------------------------------------------------------------- #
# Output schema                                                                #
# --------------------------------------------------------------------------- #

class LineItem(BaseModel):
    part_number: str | None
    client_code: str | None = None  # the client's own material / item code (their SKU), if printed
    make: str | None = None         # brand / make as printed (CTP, ITR, BN, Imp ...), if any
    sku: str | None = None          # OUR SKU, when the document has a SKU Code column (our own quotations)
    description: str | None
    quantity: float | None
    unit: str | None
    rate: float | None      # unit price before tax
    amount: float | None    # line total as printed


class InvoiceExtraction(BaseModel):
    document_type: Literal["invoice", "quotation", "purchase_order", "delivery_note", "other"]
    company_name: str | None   # the company that issued the document (seller / supplier)
    buyer_name: str | None
    invoice_number: str | None
    invoice_date: str | None   # as printed
    currency: str | None
    total_amount: float | None
    subtotal: float | None = None  # products total before tax and charges, as printed
    line_items: list[LineItem]
    warnings: list[str]        # anything unreadable or uncertain


def _nullable(t: str) -> dict:
    return {"anyOf": [{"type": t}, {"type": "null"}]}


# Hand-written strict JSON schema for structured outputs (mirrors the models above).
_LINE_SCHEMA = {
    "type": "object",
    "properties": {
        "part_number": _nullable("string"),
        "client_code": _nullable("string"),
        "make": _nullable("string"),
        "sku": _nullable("string"),
        "description": _nullable("string"),
        "quantity": _nullable("number"),
        "unit": _nullable("string"),
        "rate": _nullable("number"),
        "amount": _nullable("number"),
    },
    "required": ["part_number", "client_code", "make", "sku", "description", "quantity", "unit", "rate", "amount"],
    "additionalProperties": False,
}
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "document_type": {"type": "string", "enum": ["invoice", "quotation", "purchase_order", "delivery_note", "other"]},
        "company_name": _nullable("string"),
        "buyer_name": _nullable("string"),
        "invoice_number": _nullable("string"),
        "invoice_date": _nullable("string"),
        "currency": _nullable("string"),
        "total_amount": _nullable("number"),
        "subtotal": _nullable("number"),
        "line_items": {"type": "array", "items": _LINE_SCHEMA},
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["document_type", "company_name", "buyer_name", "invoice_number", "invoice_date",
                 "currency", "total_amount", "subtotal", "line_items", "warnings"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You read business documents (invoices, quotations, purchase orders) for a spare-parts \
company and extract their data exactly as printed.

Rules:
- Copy part numbers exactly as printed, including dashes, dots and suffixes (e.g. "6150-31-1351.KZ"). \
Never invent, complete or correct a part number. If a line has no part number, use null.
- If the part number is only inside the description text, put it in part_number and keep the rest as description.
- A machine model (e.g. JCB345, JS345, PC200-8, D85ESS-2, CAT 320D, EC480) is NOT a part number: keep it in the \
description. If no part number is written, use null (it can be looked up later).
- client_code is the customer's own material/item code when it is printed separately from the part number \
(e.g. "1300044516" above "TRACK LINK LH - 14733931"); otherwise null.
- sku is filled ONLY when the document has a "SKU" / "SKU Code" column (our own codes, like "AE12013.WH"): \
copy it exactly; otherwise null. Never put a part number or the buyer's code in sku.
- A column named Item Code / Material Code often holds the BUYER's internal code (e.g. "3183000122"), while \
the manufacturer part number is written in the description (e.g. "TIP LONG - 1U3352 FORGING RC"). Then \
part_number is the number from the description ("1U3352") and the buyer's code goes in client_code.
- make is the brand / make of the item when it is printed for that line (a Make or Brand column, or a word \
like CTP, ITR, BN, Imp, Genuine, OEM written with the item); otherwise null. A machine maker named only as the \
machine (e.g. "CAT 320D") is not the make.
- company_name is the company that ISSUED the document (seller / supplier, usually at the top or in the letterhead). \
buyer_name is the customer it is addressed to.
- rate is the unit price before tax. amount is the line total as printed. Write numbers without currency \
symbols or thousands separators (e.g. 1,250.50 -> 1250.5). Do not calculate values that are not printed; use null.
- Include every product line in order. Skip tax, freight, discount and total rows; they are not line items.
- subtotal is the printed total of the product lines BEFORE tax, freight and other charges (labels like \
"Sub Total", "Total Taxable Value", "Basic Amount", "Total before tax"). total_amount is the final total \
including tax and charges. Copy both as printed; use null when one is not printed. Never calculate them.
- If something is unreadable or uncertain, still give your best reading and add a short note to warnings \
(e.g. "Line 3 quantity unclear").
- If the document is not an invoice/quotation/order, set document_type to "other" and return no line items."""


# --------------------------------------------------------------------------- #
# Claude call                                                                  #
# --------------------------------------------------------------------------- #

def detect_media_type(filename: str | None, content_type: str | None, data: bytes) -> str:
    """Trust the file's magic bytes first, then the extension, then the browser's content type."""
    if data[:5] == b"%PDF-":
        return PDF_TYPE
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    ext = os.path.splitext(filename or "")[1].lower()
    if data[:4] == b"PK\x03\x04" and ext in (".xlsx", ".xlsm", ""):      # .xlsx is a zip file
        return XLSX_TYPE
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" and ext in (".xls", ""):  # old Excel
        return XLS_TYPE
    if ext in EXTENSION_TYPES:
        return EXTENSION_TYPES[ext]
    if content_type in IMAGE_TYPES or content_type == PDF_TYPE or content_type in SHEET_TYPES:
        return content_type
    raise ExtractionError("Unsupported file. Upload a PDF, an image (JPG, PNG, WEBP) or a spreadsheet "
                          "(Excel .xlsx / .xls, or .csv).", 415)


def _client() -> anthropic.Anthropic:
    # An empty ANTHROPIC_API_KEY= line in .env would shadow other credentials; drop it.
    if os.environ.get("ANTHROPIC_API_KEY", None) == "":
        del os.environ["ANTHROPIC_API_KEY"]
    try:
        return anthropic.Anthropic(timeout=AI_CALL_TIMEOUT_SECONDS, max_retries=1)  # never wait for ever
    except anthropic.AnthropicError as exc:
        raise ExtractionError(
            "Claude API key is missing. Add ANTHROPIC_API_KEY=... to .env and restart the server.", 503) from exc


EMAIL_TEXT_INSTRUCTION = ("This is the text of an email (a quotation, order or enquiry may be typed in it). "
                          "Extract the document data from it. The sender's company is company_name.")
SHEET_TEXT_INSTRUCTION = ("This is the content of a spreadsheet (Excel or CSV), one row per line, cells separated "
                          "by tabs. It may be a purchase order, enquiry, quotation or invoice. Extract the document "
                          "data from it. The company that made the document is company_name.")
MAX_TEXT_CHARS = 60_000


def _text_prompt(text: str, kind: str) -> str:
    if kind == "sheet":
        return f"{SHEET_TEXT_INSTRUCTION}\n\n<spreadsheet>\n{text}\n</spreadsheet>"
    return f"{EMAIL_TEXT_INSTRUCTION}\n\n<email>\n{text}\n</email>"


def call_claude(data: bytes | None, media_type: str | None, text: str | None = None,
                kind: str = "email") -> InvoiceExtraction:  # fmt: skip
    """Read a file (data + media_type) or, with `text`, the plain text of an email or a spreadsheet."""
    if text is not None:
        content = [{"type": "text", "text": _text_prompt(text, kind)}]
    else:
        b64 = base64.standard_b64encode(data).decode("ascii")
        if media_type == PDF_TYPE:
            file_block = {"type": "document", "source": {"type": "base64", "media_type": PDF_TYPE, "data": b64}}
        else:
            file_block = {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}}
        content = [file_block, {"type": "text", "text": "Extract the document data."}]

    try:
        response = _client().beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # if this model declines, the API retries on a suitable fallback model
            output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
            messages=[{"role": "user", "content": content}],
        )
    except TypeError as exc:
        # The SDK raises TypeError("Could not resolve authentication method...") when no credentials exist.
        if "authentication" not in str(exc):
            raise
        raise ExtractionError(
            "Claude API key is missing. Add ANTHROPIC_API_KEY=... to .env and restart the server.", 503) from exc
    except anthropic.AuthenticationError as exc:
        raise ExtractionError("Claude API key is invalid. Check ANTHROPIC_API_KEY in .env.", 503) from exc
    except anthropic.PermissionDeniedError as exc:
        raise ExtractionError(f"Claude API refused access: {exc.message}", 503) from exc
    except anthropic.RateLimitError as exc:
        raise ExtractionError("Claude API is busy (rate limit). Wait a minute and try again.", 429) from exc
    except anthropic.BadRequestError as exc:
        raise ExtractionError(f"Claude could not read this file: {exc.message}", 422) from exc
    except anthropic.APIStatusError as exc:
        raise ExtractionError(f"Claude API error {exc.status_code}. Try again in a moment.", 502) from exc
    except anthropic.APIConnectionError as exc:
        raise ExtractionError("Could not reach the Claude API. Check the internet connection.", 502) from exc

    log.info("extraction request_id=%s stop=%s usage_in=%s usage_out=%s", response._request_id,
             response.stop_reason, response.usage.input_tokens, response.usage.output_tokens)
    if response.stop_reason == "refusal":
        raise ExtractionError("The AI declined to read this document.", 422)
    if response.stop_reason == "max_tokens":
        raise ExtractionError("The document is too long to read in one go. Split it into smaller files.", 422)

    text = next((b.text for b in response.content if b.type == "text"), None)
    return parse_extraction(text)


# --------------------------------------------------------------------------- #
# Gemini call                                                                  #
# --------------------------------------------------------------------------- #

GEMINI_DEFAULT_MODEL = "gemini-4-hydrogen"
_GEMINI_STOPPED = {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY",
                   "IMAGE_PROHIBITED_CONTENT", "MODEL_ARMOR"}


def _without_additional_properties(schema: Any) -> Any:
    """Same schema minus `additionalProperties` (Pydantic still rejects extra fields afterwards)."""
    if isinstance(schema, dict):
        return {k: _without_additional_properties(v) for k, v in schema.items() if k != "additionalProperties"}
    if isinstance(schema, list):
        return [_without_additional_properties(v) for v in schema]
    return schema


GEMINI_SCHEMA = _without_additional_properties(OUTPUT_SCHEMA)


def _gemini_client():
    key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        raise ExtractionError("Gemini API key is missing. Get a free key at aistudio.google.com (Get API key), "
                              "add GEMINI_API_KEY=... to .env and restart the server.", 503)
    from google import genai  # imported here so the app runs without it when Gemini isn't used

    from google.genai import types

    # Each call stops after AI_CALL_TIMEOUT_SECONDS: without a limit one unanswered call waited for ever.
    return genai.Client(api_key=key, http_options=types.HttpOptions(timeout=AI_CALL_TIMEOUT_SECONDS * 1000))


def gemini_model() -> str:
    return (os.getenv("GEMINI_MODEL") or GEMINI_DEFAULT_MODEL).strip().removeprefix("models/")


# Google answers 500/502/503/504 when its servers are busy. Those are tried again after a short wait.
GEMINI_BUSY_CODES = (500, 502, 503, 504)
GEMINI_RETRY_WAITS = (5, 15)  # seconds before the 2nd and 3rd try
# Time limits, so one document can never keep a reader waiting for ever:
AI_CALL_TIMEOUT_SECONDS = 90        # one call to Gemini / Claude
GEMINI_TOTAL_SECONDS = 150          # all tries together: no new try is started after this


def _gemini_generate(client, model, contents, config, errors, httpx):
    started = time.monotonic()
    for attempt, wait in enumerate((*GEMINI_RETRY_WAITS, None), start=1):
        try:
            return client.models.generate_content(model=model, contents=contents, config=config)
        except errors.APIError as exc:
            if exc.code not in GEMINI_BUSY_CODES or wait is None or _out_of_time(started, wait):
                raise
            log.warning("gemini busy (error %s), try %s, waiting %ss", exc.code, attempt, wait)
        except httpx.TransportError:  # includes "no answer within AI_CALL_TIMEOUT_SECONDS"
            if wait is None or _out_of_time(started, wait):
                raise
            log.warning("gemini not reachable, try %s, waiting %ss", attempt, wait)
        time.sleep(wait)


def _net_errors():
    """Network error classes of BOTH http libraries: google-genai uses its own copy ("httpx2"), so catching
    only httpx missed its timeouts (an unanswered Gemini call ended as a 500 crash instead of a clear message)."""
    import types as _t

    import httpx
    transport, timeout, http = [httpx.TransportError], [httpx.TimeoutException], [httpx.HTTPError]
    try:
        import httpx2
        transport.append(httpx2.TransportError)
        timeout.append(httpx2.TimeoutException)
        http.append(httpx2.HTTPError)
    except ImportError:
        pass
    return _t.SimpleNamespace(TransportError=tuple(transport), TimeoutException=tuple(timeout), HTTPError=tuple(http))


def _out_of_time(started: float, wait: float) -> bool:
    """A new try needs at least 30 s; don't start one that would run past GEMINI_TOTAL_SECONDS."""
    return time.monotonic() - started + wait + 30 > GEMINI_TOTAL_SECONDS


def call_gemini(data: bytes | None, media_type: str | None, text: str | None = None,
                kind: str = "email") -> InvoiceExtraction:  # fmt: skip
    """Read a file (data + media_type) or, with `text`, the plain text of an email or a spreadsheet."""
    from google.genai import errors, types

    httpx = _net_errors()
    model = gemini_model()
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        response_mime_type="application/json",
        response_json_schema=GEMINI_SCHEMA,
        max_output_tokens=65536,
        thinking_config=types.ThinkingConfig(thinking_level=(os.getenv("GEMINI_THINKING") or "high").strip().upper()),
    )
    if text is not None:
        contents = [_text_prompt(text, kind)]
    else:
        contents = [types.Part.from_bytes(data=data, mime_type=media_type), "Extract the document data."]
    client = _gemini_client()
    try:
        response = _gemini_generate(client, model, contents, config, errors, httpx)
    except errors.APIError as exc:
        msg = exc.message or str(exc)
        if exc.code in (401, 403) or (exc.code == 400 and "api key" in msg.lower()):
            raise ExtractionError("Gemini API key is invalid or not allowed. Check GEMINI_API_KEY in .env.", 503) from exc
        if exc.code == 404:
            raise ExtractionError(f"Gemini model '{model}' was not found. Set GEMINI_MODEL in .env to a model "
                                  "listed in AI Studio.", 503) from exc
        if exc.code == 429:
            raise ExtractionError(f"Gemini limit reached for '{model}' (the free tier has a small daily limit, and "
                                  "some models are not free). Wait and try again, or set GEMINI_MODEL in .env to "
                                  "a free Flash model.", 429) from exc
        if exc.code == 400:
            raise ExtractionError(f"Gemini could not read this file: {msg}", 422) from exc
        if exc.code in GEMINI_BUSY_CODES:
            raise ExtractionError(f"Google's AI is busy right now (error {exc.code}). It was tried "
                                  f"{len(GEMINI_RETRY_WAITS) + 1} times. Please try again in a few minutes. For a digital "
                                  "PDF or an Excel file, choose Reader \"AEE Agent first\": it doesn't need Google.", 503) from exc
        raise ExtractionError(f"Gemini API error {exc.code}. Try again in a moment.", 502) from exc
    except httpx.TimeoutException as exc:
        raise ExtractionError(f"Google's AI did not answer in time (limit {AI_CALL_TIMEOUT_SECONDS} seconds per try). "
                              "Try again in a few minutes, or use AEE Agent for digital PDFs and Excel files.", 504) from exc
    except httpx.HTTPError as exc:
        raise ExtractionError("Could not reach the Gemini API. Check the internet connection.", 502) from exc

    candidate = (response.candidates or [None])[0]
    finish = getattr(getattr(candidate, "finish_reason", None), "value", None) or str(
        getattr(candidate, "finish_reason", "") or "")
    usage = getattr(response, "usage_metadata", None)
    log.info("gemini extraction model=%s finish=%s usage_in=%s usage_out=%s", model, finish,
             getattr(usage, "prompt_token_count", None), getattr(usage, "candidates_token_count", None))
    if candidate is None or finish in _GEMINI_STOPPED:
        raise ExtractionError("Gemini declined to read this document.", 422)
    if finish == "MAX_TOKENS":
        raise ExtractionError("The document is too long to read in one go. Split it into smaller files.", 422)
    try:
        text = response.text
    except (ValueError, AttributeError):
        text = None
    return parse_extraction(text)


def parse_extraction(text: str | None) -> InvoiceExtraction:
    """Validate Claude's JSON. Fails with a clear message instead of a crash."""
    if not text:
        raise ExtractionError("The AI returned no data. Try again.", 502)
    try:
        return InvoiceExtraction.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as exc:
        log.error("Invalid extraction JSON: %s | %.500s", exc, text)
        raise ExtractionError("The AI returned data in an unexpected format. Try again.", 502) from exc


# --------------------------------------------------------------------------- #
# Extraction + product matching                                                #
# --------------------------------------------------------------------------- #

def _fill_from_amount(item: LineItem) -> str | None:
    """The reader found the line Amount and Qty but no Rate (a rate cell split over two lines, a merged cell...):
    the rate is Amount ÷ Qty, shown with a note to check. And Qty × Rate as the amount when only that is missing."""
    if item.rate is None and item.amount is not None and item.quantity:
        item.rate = round(item.amount / item.quantity, 2)
        return f"Rate was not read on the document: {item.rate:,.2f} = Amount {item.amount:,.2f} ÷ Qty {item.quantity:g}. Please check."
    if item.amount is None and item.rate is not None and item.quantity is not None:
        item.amount = round(item.quantity * item.rate, 2)
    return None


def _amount_check(item: LineItem) -> str | None:
    if item.quantity is None or item.rate is None or item.amount is None:
        return None
    expected = item.quantity * item.rate
    if abs(expected - item.amount) > max(1.0, 0.01 * abs(item.amount)):
        return f"Qty × Rate = {expected:,.2f} but Amount = {item.amount:,.2f}. Please check."
    return None


# Metric size in a description: "BOLT M16X75-G10.9" -> "M16X75". Your list names bolts by size
# ("M16X75 MM"), while customers often write their OEM number (1316/3717Z) as the part number.
_SIZE = re.compile(r"(?<![A-Z0-9])M\s?(\d{1,2}(?:\.\d+)?)\s*[X×*]\s*(\d{1,4}(?:\.\d+)?)(?![0-9.])", re.I)


def size_queries(*texts: str | None) -> list[str]:
    out = []
    for t in texts:
        for a, b in _SIZE.findall(t or ""):
            out.append(f"M{a}X{b}")
    return list(dict.fromkeys(out))


def _add_size_options(conn, items: list[LineItem], matched: list[dict[str, Any]]) -> None:
    """A line not found exactly by its part number also gets the products named by the size in its
    description, as extra choices (never picked by itself)."""
    asks = [(i, q) for i, (item, m) in enumerate(zip(items, matched)) if m["status"] != "found"
            for q in size_queries(item.description, item.part_number)]
    if not asks:
        return
    found = bulk_search(conn, [{"query": q, "qty": None} for _, q in asks])
    for (i, q), s in zip(asks, found):
        m = matched[i]
        have = {r["id"] for r in m["results"]}
        extra = [{**r, "is_exact": False, "matched_by": "size in description", "size_match": q}
                 for r in s["results"] if r["id"] not in have]
        if extra:
            m["results"] = sorted(m["results"] + extra, key=lambda r: -r["score"])[:8]
            m["status"] = "did_you_mean"


# ---- make (brand) -------------------------------------------------------------
# The make is in the MAKE column ("ITR", "CTP / ITR", "CTP (Sample)") and often also at the end of the
# part number ("7Y1434.ITR", "M20X50 MM.MPS/UNB"). A few spellings mean the same make.
MAKE_ALIASES = {"INDIAN": "IND", "IMPORTED": "IMP", "KOMATSU": "KOM", "UNBRACO": "UNB", "GENUINE": "OEM"}
_MAKE_SPLIT = re.compile(r"[^A-Z0-9]+")


def make_tokens(text: str | None) -> set[str]:
    words = {w for w in _MAKE_SPLIT.split((text or "").upper()) if len(w) >= 2 and not w.isdigit()}
    return {MAKE_ALIASES.get(w, w) for w in words}


def product_makes(p: dict[str, Any]) -> set[str]:
    suffix = (p.get("part_number") or "").split(".", 1)[1] if "." in (p.get("part_number") or "") else ""
    return make_tokens((p.get("extra") or {}).get("MAKE")) | make_tokens(suffix)


def is_sample(p: dict[str, Any]) -> bool:
    """Sample pieces ('1024139.Sample', MAKE 'CTP (Sample)'): never picked by themselves."""
    return "SAMPLE" in f"{p.get('part_number') or ''} {(p.get('extra') or {}).get('MAKE') or ''}".upper()


def _apply_make(item: LineItem, m: dict[str, Any]) -> None:
    """Part number + make on the document -> the one SKU of that make is marked (`make_match`) and put
    first; the page picks it, and the other makes stay as options. With no make column, a make word in
    the description counts only if it is one of these candidates' makes ('BOLT M20X50 CTP')."""
    for r in m["results"]:
        r["is_sample"] = is_sample(r)
    q = normalize_part_number(item.part_number) or ""
    if not q:
        return
    # Only a FULL part number counts: exact, or exactly the number before the make suffix
    # ("7Y1434" = "7Y1434.ITR"). A partial number ("7Y143") never picks by make.
    def full(r: dict[str, Any]) -> bool:
        base = normalize_part_number((r.get("part_number") or "").split(".")[0]) or ""
        return bool(r.get("is_exact")) or base == q

    cands = [r for r in m["results"] if not r["is_sample"] and full(r)]
    if len(cands) < 1:
        return
    if item.make:
        want = make_tokens(item.make)
    else:
        known = set().union(*(product_makes(r) for r in cands))
        want = make_tokens(item.description) & known
    if not want:
        return
    hits = [r for r in cands if want & product_makes(r)]
    if len(hits) == 1:
        hit = hits[0]
        hit["make_match"] = item.make or " ".join(sorted(want))
        m["results"] = [hit] + [r for r in m["results"] if r is not hit]


def _part_from_description(conn, items: list[LineItem], matched: list[dict[str, Any]]) -> None:
    """A line whose part number isn't found, but whose description holds a number that IS in your list
    (APCO: "Item Code 3183000122" + "TIP LONG - 1U3352"): search that number instead. The first number
    is kept as the client code. Only numbers from your list are used, never a guess."""
    todo = [i for i, (it, m) in enumerate(zip(items, matched)) if m["status"] == "not_found" and it.description]
    if not todo:
        return
    from app.pdf_reader import Catalog, pick_part_number  # local import avoids a circular import

    catalog = Catalog.load(conn)
    asks = []
    for i in todo:
        it = items[i]
        part, known = pick_part_number(it.description, catalog, {x for x in (it.part_number, it.client_code) if x})
        if part and known and normalize_part_number(part) != normalize_part_number(it.part_number):
            asks.append((i, part))
    found = bulk_search(conn, [{"query": p, "qty": None} for _, p in asks], options_per_line=10) if asks else []
    for (i, part), s in zip(asks, found):
        if s["status"] != "not_found":
            it = items[i]
            it.client_code = it.client_code or it.part_number
            it.part_number = part
            matched[i] = s


def match_extraction(conn, extraction: InvoiceExtraction) -> dict[str, Any]:
    """Run each extracted line through the product search."""
    from app.search import MAX_BULK_LINES

    if len(extraction.line_items) > MAX_BULK_LINES:
        raise ExtractionError(
            f"This file has {len(extraction.line_items):,} item lines; Upload document reads at most {MAX_BULK_LINES} "
            "per file. It looks like a stock list or a register, not a single PO / invoice. Split it into smaller "
            "files, or paste the part numbers into Multiple search.", 413)
    # our own SKU (a SKU Code column, as on AEE quotations) identifies the product exactly
    queries = [{"query": li.sku or li.part_number or li.description, "qty": None} for li in extraction.line_items]
    # more suggestions than Multiple search shows, so the SKU of the printed make is not cut off
    matched = bulk_search(conn, queries, options_per_line=10) if queries else []
    _part_from_description(conn, extraction.line_items, matched)
    _add_size_options(conn, extraction.line_items, matched)
    for item, m in zip(extraction.line_items, matched):
        _apply_make(item, m)
        if m["status"] == "did_you_mean":
            m["results"] = m["results"][:5]
    lines = []
    for item, m in zip(extraction.line_items, matched):
        filled = _fill_from_amount(item)
        lines.append({
            "line": m["line"],
            "invoice": item.model_dump(),
            "searched_by": "part_number" if item.part_number else ("description" if item.description else None),
            "status": m["status"] if m["status"] != "empty" else "not_found",
            "results": m["results"],
            "check": filled or _amount_check(item),
        })
    header = extraction.model_dump(exclude={"line_items"})
    summary = {s: sum(1 for x in lines if x["status"] == s) for s in ("found", "did_you_mean", "not_found")}
    return {"document": header, "summary": summary, "lines": lines}


READER_MODES = ("local", "auto", "gemini", "claude")


READER_CHOICES = {"free": "local", "local": "local", "both": "auto", "auto": "auto", "gemini": "gemini",
                  "claude": "claude"}  # what a caller may ask for (the Supplier Hub setting) -> mode  # fmt: skip


def reader_mode(override: str | None = None) -> str:
    """INVOICE_READER from .env, unless the caller asks for a reader: free / both / gemini / claude."""
    if override and override.strip():
        mode = READER_CHOICES.get(override.strip().lower())
        if not mode:
            raise ExtractionError(f"reader must be one of free, both, gemini, claude (got '{override}').", 400)
        return mode
    mode = (os.getenv("INVOICE_READER") or "local").strip().lower()
    if mode not in READER_MODES:
        raise ExtractionError(f"INVOICE_READER in .env must be one of {', '.join(READER_MODES)} (got '{mode}').", 503)
    return mode


def ai_provider(mode: str) -> str:
    """Which AI reads scans/photos: the mode itself, else INVOICE_AI, else whichever key is set (Gemini first)."""
    if mode in ("gemini", "claude"):
        return mode
    chosen = (os.getenv("INVOICE_AI") or "").strip().lower()
    if chosen in ("gemini", "claude"):
        return chosen
    if not (os.getenv("GEMINI_API_KEY") or "").strip() and (os.getenv("ANTHROPIC_API_KEY") or "").strip():
        return "claude"
    return "gemini"


def ai_available(mode: str) -> bool:
    """An AI reader is switched on AND its key is in .env."""
    if mode == "local":
        return False
    key = "GEMINI_API_KEY" if ai_provider(mode) == "gemini" else "ANTHROPIC_API_KEY"
    return bool((os.getenv(key) or "").strip())


NEEDS_AI = ("This is a scanned PDF or a photo: AEE Agent can only read digital PDFs (from billing "
            "software) and text typed in an email. Ask for the original PDF, or choose a reader with "
            "Gemini (and add its key) to read scans.")  # fmt: skip


def read_with_ai(provider: str, data: bytes | None, media_type: str | None, text: str | None = None,
                 kind: str = "email") -> InvoiceExtraction:  # fmt: skip
    call = call_gemini if provider == "gemini" else call_claude
    extraction = call(data, media_type, text=text, kind=kind)
    name = "Gemini" if provider == "gemini" else "Claude"
    extraction.warnings.insert(0, f"Read by {name} AI: please check every part number and quantity.")
    return extraction


def extract_invoice(conn, data: bytes, filename: str | None, content_type: str | None,
                    reader: str | None = None) -> dict[str, Any]:  # fmt: skip
    """Read one uploaded file; INVOICE_READER (or `reader`) decides who reads it (see the module docstring)."""
    if not data:
        raise ExtractionError("The file is empty.", 400)
    if len(data) > MAX_UPLOAD_BYTES:
        raise ExtractionError("The file is larger than 20 MB (the maximum). Send a smaller PDF or photo.", 413)
    media_type = detect_media_type(filename, content_type, data)
    mode = reader_mode(reader)
    info: dict[str, Any] = {}
    if media_type in SHEET_TYPES:
        # Excel / CSV: AEE Agent reads the cells (free). Gemini gets the cells as text when it is the
        # chosen reader, or (auto) when AEE Agent finds no item table. The file itself is never sent.
        from app.sheet_reader import read_spreadsheet  # local import avoids a circular import

        extraction, info, text = read_spreadsheet(conn, data, media_type)
        ai = mode if mode in ("gemini", "claude") else (ai_provider(mode) if mode == "auto" and
                                                         not extraction.line_items and ai_available(mode) else None)
        if ai:
            gstin = info.get("supplier_gstin")
            extraction = read_with_ai(ai, None, None, text=text[:MAX_TEXT_CHARS], kind="sheet")
            info = {"method": ai, "supplier_gstin": gstin}
    elif mode in ("gemini", "claude"):
        extraction, info["method"] = read_with_ai(mode, data, media_type), mode
    elif media_type != PDF_TYPE:
        if mode == "local":
            raise ExtractionError(
                "Photos and scanned images can't be read by AEE Agent alone. Please upload the invoice as a "
                "PDF (the original from the supplier's billing software), or choose \"AEE Agent + Gemini "
                "for scans\" as the reader.", 415)
        if not ai_available(mode):
            raise ExtractionError(NEEDS_AI, 415)
        provider = ai_provider(mode)
        extraction, info["method"] = read_with_ai(provider, data, media_type), provider
    else:
        from app.pdf_reader import read_pdf_invoice  # local import avoids a circular import

        try:
            extraction, info = read_pdf_invoice(conn, data)
        except NoTextInPdf:
            if mode != "auto":
                raise
            if not ai_available(mode):
                raise ExtractionError(NEEDS_AI, 422) from None
            provider = ai_provider(mode)              # scanned PDF: only the AI can read it
            extraction, info = read_with_ai(provider, data, media_type), {"method": provider}
        else:
            if mode == "auto" and not extraction.line_items and ai_available(mode):  # free reader found no lines
                gstin = info.get("supplier_gstin")
                provider = ai_provider(mode)
                extraction, info = read_with_ai(provider, data, media_type), {"method": provider,
                                                                              "supplier_gstin": gstin}
    result = match_extraction(conn, extraction)
    result["document"]["supplier_gstin"] = info.get("supplier_gstin")
    result["method"] = info.get("method")
    result["file"] = {"name": filename, "type": media_type}
    return result


def extract_text(conn, text: str, reader: str | None = None) -> dict[str, Any]:
    """Read items typed in an email (no attachment). The free text reader first; the AI reader only
    when it is switched on and has a key, and the free reader found nothing (INVOICE_READER=auto), or
    always (INVOICE_READER=gemini / claude)."""
    from app.text_reader import might_have_items, read_email_text  # local import avoids a circular import

    text = (text or "").strip()
    if len(text) < 10:
        raise ExtractionError("The email text is empty.", 400)
    mode = reader_mode(reader)
    extraction, method = None, "local_text"
    if mode in ("local", "auto"):
        extraction = read_email_text(conn, text[:MAX_TEXT_CHARS])
    no_items = extraction is not None and not extraction.line_items
    if (extraction is None or (no_items and might_have_items(text))) and ai_available(mode):
        # (auto: an email with no quantity, price or table, e.g. "Noted, thanks", is not sent to the AI)
        method = ai_provider(mode)
        extraction = read_with_ai(method, None, None, text=text[:MAX_TEXT_CHARS])
    if extraction is None:  # gemini / claude mode without a key
        raise ExtractionError("The AI reader is switched on but its key is missing in the platform's .env.", 503)
    result = match_extraction(conn, extraction)
    result["document"]["supplier_gstin"] = None
    result["method"] = method
    result["file"] = None
    return result
