"""Part number finder for items written without a part number ("JCB345 CARRIER ROLLER ASSY").

1. Memory first: part numbers a person approved before for the same description (table
   part_lookups) - free, instant, no AI.
2. Otherwise Gemini with Google Search looks up the OEM (genuine) part number and returns the web
   pages it used. Every suggestion is then checked against your product list (found / did you mean
   / not found).

Rule of this platform: the AI only SUGGESTS. Nothing is saved or used until a person approves a
suggestion (approve() is called by the "Use" button), and only then is it remembered.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from app.extraction import ExtractionError, _gemini_client, ai_available, gemini_model, reader_mode
from app.search import bulk_search

log = logging.getLogger("part_lookup")

MAX_ITEMS = 15

PROMPT = """You are an expert in spare parts for earthmoving and construction machines (JCB, Caterpillar,
Komatsu, Volvo, Tata Hitachi, Hyundai, BEML, Liebherr, Doosan, Kobelco, Case, XCMG, SANY ...).

For each item below, find the part number with Google Search.
Rules:
- The machine model (e.g. JCB345 / JS345, JCB385, PC200-8, D85ESS-2, CAT 320D, EC480) is NOT a part
  number. Use it to find the right part for that machine.
- Prefer the OEM (genuine) part number of the machine maker. If you also find common aftermarket
  numbers (ITR, Berco, VTM ...), you may add them as kind "aftermarket".
- Never invent or guess a number. Only give a part number you saw on a web page for this exact
  machine and part, and give that page's URL. If you are not sure, return no suggestion for that item.
- Give at most 3 suggestions per item, the best first.

Reply with JSON only, no other text:
{"items": [{"index": 1, "suggestions": [{"part_number": "...", "brand": "JCB", "kind": "OEM",
  "confidence": "high|medium|low", "why": "one short sentence", "source_url": "https://..."}]}]}

Items:
"""


def query_key(text: str) -> str:
    """'JCB345 CARRIER ROLLER ASSY 24 NOS.' -> 'jcb345 carrier roller assy'"""
    t = re.sub(r"^\s*\d{1,3}[.)]?\s+(?=[a-z])", "", (text or "").lower())  # serial number "1 " / "2. "
    t = re.sub(r"\b\d+(\.\d+)?\s*(nos?|pcs?|pieces?|sets?|units?)\b\.?", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def remembered(conn, text: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT part_number, brand, source_url, times_approved FROM part_lookups WHERE query_key = %s",
                    (query_key(text),))  # fmt: skip
        return cur.fetchone()


def approve(conn, text: str, part_number: str, brand: str | None = None, source_url: str | None = None) -> dict:
    """A person approved this part number for this description: remember it."""
    key, part_number = query_key(text), (part_number or "").strip()
    if not key or not part_number:
        raise ExtractionError("Description and part number are required.", 400)
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO part_lookups (query_key, query_text, part_number, brand, source_url)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (query_key) DO UPDATE SET
                   part_number = EXCLUDED.part_number, brand = EXCLUDED.brand, source_url = EXCLUDED.source_url,
                   times_approved = CASE WHEN part_lookups.part_number = EXCLUDED.part_number
                                         THEN part_lookups.times_approved + 1 ELSE 1 END,
                   last_used_at = now()
               RETURNING part_number, times_approved""",
            (key, text.strip()[:500], part_number, brand, source_url),
        )
        row = cur.fetchone()
    conn.commit()
    return dict(row)


# --- your own product list (free) ---------------------------------------------------------------

_STOP = {"ASSY", "ASSEMBLY", "ASSLY", "ASSL", "NOS", "PCS", "FOR", "THE", "AND", "WITH", "NEW", "SET", "KIT",
         "SPARE", "SPARES", "PART", "PARTS", "TYPE", "EXCAVATOR", "MACHINE", "COMPLETE", "GENUINE", "PRICE"}  # fmt: skip


def _model_keys(text: str) -> set[str]:
    """'JCB345' -> {'JCB345', 'JS345'} (JCB tracked excavators are the JS series; the list writes JS-345)."""
    from app.text_reader import MACHINE_MODEL

    keys = set()
    for m in MACHINE_MODEL.finditer(text or ""):
        norm = re.sub(r"[^A-Z0-9]", "", m.group(0).upper())
        keys.add(norm)
        jcb = re.match(r"^(JCB|JS)(\d{2,4})", norm)
        if jcb:
            keys |= {"JS" + jcb.group(2), "JCB" + jcb.group(2)}
    return keys


def _has_word(word: str, hay: str) -> bool:
    """Whole word, singular or plural: ROLLER / ROLLERS, not TOP inside STOPPER."""
    stem = word[:-1] if word.endswith("S") and not word.endswith("SS") and len(word) > 4 else word
    return re.search(rf"(?<![A-Z]){re.escape(stem)}S?(?![A-Z])", hay) is not None


def catalog_candidates(conn, description: str, limit: int = 3, context: str = "") -> list[dict]:
    """Products whose machine model matches and whose name has the same words ("carrier roller").
    The context (email subject) is used only to find the machine model when the item doesn't name one."""
    from app.text_reader import MACHINE_MODEL

    models = _model_keys(description) or _model_keys(context)
    words = {w for w in re.findall(r"[A-Z]{3,}", MACHINE_MODEL.sub(" ", (description or "").upper())) if w not in _STOP}
    if not models or not words:
        return []
    pattern = "|".join(sorted(models))
    with conn.cursor() as cur:
        cur.execute(
            """SELECT part_number, sku, description, extra->>'MODEL' AS model, extra->>'MAKE' AS make FROM products
               WHERE is_active
                 AND regexp_replace(upper(coalesce(extra->>'MODEL', '') || ' ' || part_number), '[^A-Z0-9]', '', 'g') ~ %s
               LIMIT 500""",
            (pattern,),
        )
        rows = cur.fetchall()
    scored = []
    for r in rows:
        hay = f"{r['part_number']} {r['description'] or ''}".upper()
        hits = sum(1 for w in words if _has_word(w, hay))
        if hits:
            scored.append((hits, r))
    if not scored:
        return []
    best = max(h for h, _ in scored)
    out = []
    for hits, r in sorted(scored, key=lambda x: -x[0])[:limit]:
        if hits < best:
            break
        out.append({
            "part_number": r["part_number"], "brand": r["make"], "kind": "in your product list",
            "confidence": "high" if hits >= len(words) else "medium",
            "why": f"Your list: {r['description'] or ''} for {r['model'] or ''} (SKU {r['sku'] or '-'})",
            "source_url": None, "from": "catalog",
        })  # fmt: skip
    return out


def _parse_json(text: str | None) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    m = re.search(r"\{.*\}", text, re.S)
    try:
        return json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        log.warning("part lookup: not JSON: %.300s", text)
        return {}


def ask_gemini(items: list[dict], context: str = "") -> tuple[dict, list[dict]]:
    """One Gemini + Google Search call for all items. Returns (parsed JSON, web sources used)."""
    import httpx
    from google.genai import errors, types

    lines = "\n".join(f"{i}. {it['description']}" + (f"  (qty {it['quantity']:g})" if it.get("quantity") else "")
                      for i, it in enumerate(items, 1))  # fmt: skip
    prompt = PROMPT + lines + (f"\n\nContext from the email (may name the machine):\n{context[:1500]}" if context else "")
    config = types.GenerateContentConfig(
        tools=[types.Tool(google_search=types.GoogleSearch())],
        max_output_tokens=8192,
        thinking_config=types.ThinkingConfig(thinking_level=(os.getenv("GEMINI_THINKING") or "high").strip().upper()),
    )
    client = _gemini_client()  # keep a reference: a client that is garbage-collected closes its connection
    try:
        response = client.models.generate_content(model=gemini_model(), contents=[prompt], config=config)
    except errors.APIError as exc:
        if exc.code == 429:
            raise ExtractionError("Gemini limit reached (Google Search lookups have a daily limit). Try again later.",
                                  429) from exc  # fmt: skip
        raise ExtractionError(f"Gemini error {exc.code}: {(exc.message or '')[:200]}", 502) from exc
    except httpx.HTTPError as exc:
        raise ExtractionError("Could not reach the Gemini API. Check the internet connection.", 502) from exc
    sources = []
    cand = (response.candidates or [None])[0]
    meta = getattr(cand, "grounding_metadata", None)
    for chunk in (getattr(meta, "grounding_chunks", None) or []):
        web = getattr(chunk, "web", None)
        if web and web.uri:
            sources.append({"title": web.title or web.domain or "", "url": web.uri})
    try:
        text = response.text
    except (ValueError, AttributeError):
        text = None
    return _parse_json(text), sources


def suggest(conn, items: list[dict], context: str = "") -> list[dict]:
    """items: [{"description": "JCB345 CARRIER ROLLER ASSY", "quantity": 24}]. Returns one entry per item:
    {"description", "suggestions": [{"part_number", "brand", "kind", "confidence", "why", "source_url",
    "from": "memory" | "gemini", "match": {"status", "part_number", "sku", "description"}}], "sources": [...]}"""
    items = [it for it in (items or []) if (it.get("description") or "").strip()][:MAX_ITEMS]
    if not items:
        raise ExtractionError("No items to look up.", 400)
    out = [{"description": it["description"], "suggestions": [], "sources": []} for it in items]
    ask = []
    for i, it in enumerate(items):
        row = remembered(conn, it["description"])
        if row:  # 1. approved before
            out[i]["suggestions"].append({
                "part_number": row["part_number"], "brand": row["brand"], "kind": "approved before",
                "confidence": "high", "why": f"You approved this part number {row['times_approved']} time(s) before.",
                "source_url": row["source_url"], "from": "memory",
            })  # fmt: skip
            continue
        found = catalog_candidates(conn, it["description"], context=context)  # 2. your own product list
        if found:
            out[i]["suggestions"].extend(found)
        else:
            ask.append(i)
    if ask:  # 3. Google, through Gemini
        anything = any(e["suggestions"] for e in out)
        if not ai_available(reader_mode()):
            msg = "Not in your product list. Searching Google needs a Gemini key in the platform's .env."
            if not anything:
                raise ExtractionError(msg, 503)
            for i in ask:
                out[i]["error"] = msg
            ask = []
        else:
            try:
                parsed, sources = ask_gemini([items[i] for i in ask], context)
            except ExtractionError as exc:
                if not anything:
                    raise
                for i in ask:
                    out[i]["error"] = f"Not in your product list; Google search failed: {exc}"
                ask, parsed, sources = [], {}, []
            by_index = {}
            for x in parsed.get("items") or [] if isinstance(parsed, dict) else []:
                try:
                    by_index[int(x.get("index"))] = x
                except (AttributeError, TypeError, ValueError):
                    continue  # a broken entry from the AI is skipped, not a crash
            for n, i in enumerate(ask, 1):
                for s in (by_index.get(n, {}).get("suggestions") or [])[:3]:
                    pn = str(s.get("part_number") or "").strip()
                    if pn and len(pn) >= 4 and any(c.isdigit() for c in pn):
                        out[i]["suggestions"].append({**{k: s.get(k) for k in ("brand", "kind", "confidence", "why", "source_url")},
                                                      "part_number": pn, "from": "gemini"})  # fmt: skip
                out[i]["sources"] = sources
    # check every suggested part number against your product list
    flat = [(i, j) for i, e in enumerate(out) for j, _ in enumerate(e["suggestions"])]
    if flat:
        matched = bulk_search(conn, [{"query": out[i]["suggestions"][j]["part_number"], "qty": None} for i, j in flat])
        for (i, j), m in zip(flat, matched):
            best = (m.get("results") or [None])[0]
            out[i]["suggestions"][j]["match"] = {
                "status": m["status"] if m["status"] != "empty" else "not_found",
                "part_number": best and best.get("part_number"), "sku": best and best.get("sku"),
                "description": best and best.get("description"),
            }  # fmt: skip
    return out
