"""Product search for the search box: one query matched against part number,
SKU code and description, typo-tolerant, best results first. Read-only."""

from __future__ import annotations

import re
import threading
import time
from typing import Any

from rapidfuzz import fuzz, process

from app.config import get_settings
from app.matching import MAX_FUZZY_SCORE, description_score, fold_confusables
from app.stock_sync import attach_stock
from app.utils import clean_text, normalize_part_number, prefix_variants

# Score (0..1) per field; the best field wins:
#   exact part number / SKU      1.00
#   part number starts with q    0.95   ("9J5498" finds "9J5498.CTP")
#   SKU starts with q            0.90
#   description contains q       0.85
#   otherwise trigram similarity of part number (O/0, I/1 folded) or description
_SQL = """
WITH q AS (SELECT %(norm)s::text AS norm, %(variants)s::text[] AS variants, %(fold)s::text AS fold,
                  %(text)s::text AS txt)
SELECT p.id, p.part_number, p.part_number_norm, p.sku, p.description, p.unit, p.extra,
       round(GREATEST(
           CASE WHEN p.part_number_norm = ANY(q.variants) OR upper(p.sku) = upper(q.txt) THEN 1.0 ELSE 0 END,
           CASE WHEN q.norm <> '' AND p.part_number_norm LIKE q.norm || '%%' THEN 0.95 ELSE 0 END,
           CASE WHEN p.sku ILIKE q.txt || '%%' THEN 0.90 ELSE 0 END,
           CASE WHEN p.description ILIKE '%%' || q.txt || '%%' THEN 0.85 ELSE 0 END,
           similarity(translate(p.part_number_norm, 'OI', '01'), q.fold),
           similarity(p.description, q.txt)
       )::numeric, 3)::float AS score
FROM products p, q
WHERE p.is_active AND (
       p.part_number_norm = ANY(q.variants)
    OR (q.norm <> '' AND p.part_number_norm LIKE q.norm || '%%')
    OR (q.fold <> '' AND translate(p.part_number_norm, 'OI', '01') %% q.fold)
    OR p.sku ILIKE q.txt || '%%'
    OR p.description ILIKE '%%' || q.txt || '%%'
    OR p.description %% q.txt
)
ORDER BY score DESC, p.part_number_norm
LIMIT %(limit)s
"""


def _fuzzy_part_number(norm: str, candidate_norm: str) -> float:
    """Typo-tolerant part number score. partial_ratio lets '9J5A98' find '9J5498.CTP'."""
    if not norm or len(norm) < 4:
        return 0.0
    if norm == candidate_norm:
        return 1.0
    a, b = fold_confusables(norm), fold_confusables(candidate_norm)
    return min(max(fuzz.ratio(a, b), 0.95 * fuzz.partial_ratio(a, b)) / 100, MAX_FUZZY_SCORE)


def search_products(conn, query: str, limit: int = 20, min_similarity: float | None = None) -> dict[str, Any]:
    text = clean_text(query)
    if not text:
        raise ValueError("Type something to search.")
    if min_similarity is None:
        min_similarity = get_settings().match_trgm_min_similarity
    norm = normalize_part_number(text) or ""
    # VOE24585907 and 24585907 are the same part (PART_NUMBER_PREFIXES); both count as exact.
    # Never [""]: items without a part number have part_number_norm '' and must not count as exact.
    variants = prefix_variants(norm, get_settings().part_number_prefixes)
    with conn.cursor() as cur:
        cur.execute("SELECT set_config('pg_trgm.similarity_threshold', %s, true)", (str(min_similarity),))
        # Fetch a wide candidate set, then re-score with RapidFuzz (better on short codes and typos).
        cur.execute(_SQL, {"norm": norm, "variants": variants, "fold": fold_confusables(norm), "text": text,
                           "limit": max(limit * 10, 200)})
        candidates = cur.fetchall()
    for r in candidates:
        if r["score"] < 1.0:
            r["score"] = round(max(r["score"], _fuzzy_part_number(norm, r["part_number_norm"]),
                                   description_score(text, r["description"]) * 0.85), 3)
    # Drop weak noise using the same cut-off as /match's "Did you mean" (MATCH_SUGGEST_THRESHOLD).
    floor = get_settings().match_suggest_threshold
    results = sorted((r for r in candidates if r["score"] >= floor),
                     key=lambda r: (-r["score"], r["part_number_norm"]))[:limit]
    # "Exact" means the part number or SKU code itself was typed, not a description word.
    for r in results:
        r["is_exact"] = r["part_number_norm"] in variants or (r["sku"] or "").upper() == text.upper()
    exact = any(r["is_exact"] for r in results)
    # The number may be an OEM / other make's number written in the REPL. NO. column
    # ("47680438" -> Case1650.Segment): that is the same part, so it counts as found. It is looked up
    # even when the number is also some product's own part number: then both are shown, own part first.
    repl = replacement_matches(conn, variants)
    if not exact and not repl:
        repl = close_replacement_matches(conn, norm)  # about one typo away: "did you mean", never exact
    if repl:
        ids = {r["id"] for r in repl}
        results = [r for r in results if r["id"] not in ids] + repl
        # Same score: a product's own part number / SKU before a replacement-number match.
        results.sort(key=lambda r: (-r["score"], bool(r.get("matched_by")), r["part_number_norm"]))
        results = results[:limit]
        exact = exact or any(r["is_exact"] for r in repl)
    if exact:
        # With an exact hit, hide weak look-alikes (SEARCH_MIN_SCORE_WHEN_EXACT, default 0.80).
        results = [r for r in results if r["score"] >= get_settings().search_min_score_when_exact]
    attach_stock(conn, results)  # "stock": the IMS tab's Closing Stock (live sync)
    return {
        "query": text,
        "exact": exact,
        # When nothing matches exactly, the results are "Did you mean...?" suggestions.
        "did_you_mean": not exact and bool(results),
        "count": len(results),
        "results": results,
    }


def split_replacements(cell: str | None) -> list[str]:
    """'01010-81865 / 14X-30-78671 or 47636548' -> the separate numbers, as written.

    A slash is both a separator ('3860195/6614803') and part of some numbers (JCB '335/C2564',
    '1316/3713Z'). So for every slash written without spaces, the two pieces joined ('335/C2564')
    are also kept, next to the single pieces ('335', 'C2564'). In a kit 'A+B', A and B are also kept."""
    out: list[str] = []
    for chunk in re.split(r"[,;|\n]+|\s{2,}|\s+(?:or|OR)\s+|\s+/\s*|\s*/\s+", cell or ""):
        for part in [chunk] + (chunk.split("+") if "+" in chunk else []):
            pieces = [x.strip() for x in part.split("/") if x.strip()]
            out += pieces + [f"{a}/{b}" for a, b in zip(pieces, pieces[1:])]
    return list(dict.fromkeys(out))


def replacement_matches(conn, variants: list[str]) -> list[dict[str, Any]]:
    """Products whose replacement-number column (REPL. NO.: '01010-81865 / 14X-30-78671 / 47636548')
    lists this exact number. Each number in the cell is compared whole, never a part of one."""
    variants = [v for v in variants if v and len(v) >= 4 and any(c.isdigit() for c in v)]
    if not variants:
        return []
    # Looked up in the in-memory index of every REPL. NO. number (exact, whole numbers). Scanning every
    # product's REPL text in SQL for each line took ~36 ms per line: 14 s for a 393-line quotation.
    exact = _replacement_index(conn)["exact"]
    hits: dict[int, str] = {}
    for v in variants:
        for raw, pid in exact.get(v, []):
            hits.setdefault(pid, raw)
    if not hits:
        return []
    with conn.cursor() as cur:
        cur.execute("""SELECT id, part_number, part_number_norm, sku, description, unit, extra FROM products
                       WHERE is_active AND id = ANY(%s) ORDER BY id LIMIT 50""", (list(hits),))
        rows = cur.fetchall()
    for r in rows:
        r.update(score=1.0, is_exact=True, matched_by="replacement number", repl_match=hits[r["id"]])
    return rows


# Every REPL. NO. number in memory, for typo-tolerant lookups: [(compare key, number as written, product id)].
# Rebuilt after an import, and at most every few minutes.
# "exact": normalized number -> [(number as written, product id)], for exact REPL. NO. lookups.
_REPL_INDEX: dict[str, Any] = {"at": 0.0, "numbers": [], "keys": [], "exact": {}}
_REPL_INDEX_SECONDS = 300
_REPL_INDEX_LOCK = threading.Lock()


def clear_replacement_index() -> None:
    with _REPL_INDEX_LOCK:  # an import in the background thread must not clear it while a search builds it
        _REPL_INDEX.update(at=0.0, numbers=[], keys=[], exact={})


def _replacement_index(conn) -> dict[str, Any]:
    with _REPL_INDEX_LOCK:  # two people searching at once build it once, never half-built
        if _REPL_INDEX["at"] and time.monotonic() - _REPL_INDEX["at"] < _REPL_INDEX_SECONDS:
            return _REPL_INDEX
        prefixes = get_settings().part_number_prefixes
        with conn.cursor() as cur:
            cur.execute("SELECT p.id, e.value FROM products p, jsonb_each_text(p.extra) e "
                        "WHERE p.is_active AND e.key ILIKE 'REPL%'")
            rows = cur.fetchall()
        numbers, exact = [], {}
        for r in rows:
            for raw in split_replacements(r["value"]):
                n = normalize_part_number(raw) or ""
                if len(n) >= 4 and any(c.isdigit() for c in n):
                    numbers.append((fold_confusables(strip_prefix(n, prefixes)), raw, r["id"]))
                    exact.setdefault(n, [])
                    if all(pid != r["id"] for _, pid in exact[n]):
                        exact[n].append((raw, r["id"]))
        _REPL_INDEX.update(at=time.monotonic(), numbers=numbers, keys=[x[0] for x in numbers], exact=exact)
        return _REPL_INDEX


def close_replacement_matches(conn, norm: str, limit: int = 5) -> list[dict[str, Any]]:
    """Products with a REPL. NO. number about one typo away from `norm` (same closeness rule as
    part numbers in Multiple search). Never exact, so never picked automatically."""
    settings = get_settings()
    if len(norm) < 5 or sum(c.isdigit() for c in norm) < 3:
        return []
    q = fold_confusables(strip_prefix(norm, settings.part_number_prefixes))
    need = settings.bulk_numeric_part_min_similarity if q.isdigit() else settings.bulk_part_min_similarity
    index = _replacement_index(conn)
    best: dict[int, tuple[float, str]] = {}
    for _key, score, i in process.extract(q, index["keys"], scorer=fuzz.ratio, score_cutoff=need * 100, limit=50):
        _, raw, pid = index["numbers"][i]
        if score / 100 > best.get(pid, (0.0, ""))[0]:
            best[pid] = (score / 100, raw)
    if not best:
        return []
    with conn.cursor() as cur:
        cur.execute("SELECT id, part_number, part_number_norm, sku, description, unit, extra FROM products "
                    "WHERE is_active AND id = ANY(%s)", (list(best),))
        rows = cur.fetchall()
    for r in rows:
        s, raw = best[r["id"]]
        r.update(score=round(min(s, MAX_FUZZY_SCORE), 3), is_exact=False,
                 matched_by="replacement number (close)", repl_match=raw)
    return sorted(rows, key=lambda r: -r["score"])[:limit]


MAX_BULK_LINES = 500


def part_similarity(query_norm: str, candidate_part_number: str, candidate_norm: str,
                    prefixes: tuple[str, ...]) -> float:
    """How close a typed part number is to a product's part number, 0..1.

    Compares against the full key and the key without a make suffix (9J5498.CTP -> 9J5498),
    with/without brand prefixes (VOE), O/0 and I/1 folded. Plain edit-distance ratio, no
    partial matching, so 14733931 vs 1473309.ITR does not look similar.
    """
    base = normalize_part_number(candidate_part_number.split(".")[0]) or candidate_norm
    q = fold_confusables(strip_prefix(query_norm, prefixes))
    cands = {fold_confusables(strip_prefix(c, prefixes)) for c in (candidate_norm, base)}
    return max(fuzz.ratio(q, c) for c in cands) / 100


def strip_prefix(norm: str, prefixes: tuple[str, ...]) -> str:
    """VOE14723460 -> 14723460, so a shared brand prefix doesn't make two numbers look alike."""
    for p in prefixes:
        if norm.startswith(p) and len(norm) > len(p) + 3:
            return norm[len(p):]
    return norm


def _is_close_part(query_norm: str, r: dict, settings) -> bool:
    need = (settings.bulk_numeric_part_min_similarity if strip_prefix(query_norm, settings.part_number_prefixes).isdigit()
            else settings.bulk_part_min_similarity)
    return part_similarity(query_norm, r["part_number"], r["part_number_norm"],
                           settings.part_number_prefixes) >= need


_SKU_LIKE = re.compile(r"^AE\d", re.I)


def _exact_sku(conn, query: str) -> dict[str, Any] | None:
    """The active product with exactly this SKU (only tried for SKU-like text such as AE4582 / AE12013.WH)."""
    if not _SKU_LIKE.match(query.strip()):
        return None
    row = conn.execute("""SELECT id, part_number, part_number_norm, sku, description, unit, extra FROM products
                          WHERE is_active AND upper(sku) = upper(%s)""", (query.strip(),)).fetchone()
    if row:
        row.update(score=1.0, is_exact=True)
        attach_stock(conn, [row])
    return row


def same_part_other_make(conn, norm: str, prefixes: tuple[str, ...], limit: int = 10) -> list[dict[str, Any]]:
    """Products whose part number is exactly `norm` plus a make suffix after a dot (23C-70-51240.IND).
    Only for real part numbers (4+ characters with 3+ digits), never a part of a number."""
    if len(norm) < 4 or sum(c.isdigit() for c in norm) < 3:
        return []
    variants = set(prefix_variants(norm, prefixes)) - {""}
    rows = conn.execute("""SELECT id, part_number, part_number_norm, sku, description, unit, extra FROM products
                           WHERE is_active AND position('.' in part_number) > 0
                             AND part_number_norm LIKE ANY(%s) ORDER BY part_number_norm LIMIT 50""",
                        ([v + "%" for v in variants],)).fetchall()
    same = [r for r in rows if (normalize_part_number(r["part_number"].split(".")[0]) or "") in variants][:limit]
    for r in same:
        r.update(score=1.0, is_exact=True)
    attach_stock(conn, same)
    return same


def bulk_search(conn, lines: list[dict[str, Any]], options_per_line: int = 3) -> list[dict[str, Any]]:
    """Search many products at once (like the SEARCH tab in the sheet).

    Each line: {"query": "...", "qty": optional}. Per line returns
      status "found"        -> results = the exact match(es)
      status "did_you_mean" -> results = up to `options_per_line` suggestions to pick from
      status "not_found"    -> results = []
    Blank lines come back as status "empty" so row numbers stay aligned with the pasted list.
    """
    if len(lines) > MAX_BULK_LINES:
        raise ValueError(f"Too many lines ({len(lines)}). Search at most {MAX_BULK_LINES} at a time.")
    settings = get_settings()
    out = []
    for i, line in enumerate(lines, start=1):
        query, qty = clean_text(line.get("query")), line.get("qty")
        if not query:
            out.append({"line": i, "query": None, "qty": qty, "status": "empty", "results": []})
            continue
        own = _exact_sku(conn, query)
        if own:  # one of your SKUs, exactly: found, no need for the broad search (fast for long lists of SKUs)
            out.append({"line": i, "query": query, "qty": qty, "status": "found", "results": [own]})
            continue
        r = search_products(conn, query, limit=max(options_per_line, 10))
        suggestions = r["results"]
        norm = normalize_part_number(query) or ""
        if not r["exact"]:
            # "23C-70-51240" typed, the list has 23C-70-51240.IND and 23C-70-51240.ITR: the same part in other
            # makes. Those count as found (one make: picked; several: "choose the SKU"); look-alike numbers
            # such as 23C-70-53140 are not shown next to them.
            same = same_part_other_make(conn, norm, settings.part_number_prefixes)
            if same:
                out.append({"line": i, "query": query, "qty": qty, "status": "found", "results": same})
                continue
        if not r["exact"] and sum(c.isdigit() for c in norm) >= 3:
            # A part number was given: only suggest close spellings (about one typo), never
            # "similar-looking" numbers, which are usually different parts.
            # (Close REPL. NO. matches were already checked against the replacement number itself.)
            suggestions = [x for x in suggestions if x.get("matched_by") or _is_close_part(norm, x, settings)]
        if r["exact"]:
            status, results = "found", [x for x in r["results"] if x["is_exact"]]
        elif suggestions:
            status, results = "did_you_mean", suggestions[:options_per_line]
        else:
            status, results = "not_found", []
        out.append({"line": i, "query": query, "qty": qty, "status": status, "results": results})
    return out
