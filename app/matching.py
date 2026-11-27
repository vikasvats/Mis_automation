"""Part number matching.

Order:
  1. Saved correction for this client (corrections table).
  2. Exact match on part_number_norm.
  3. Fuzzy match on part number: pg_trgm finds candidates, RapidFuzz scores them.
     O/0 and I/1 confusion is handled here only (never in the stored key).
  4. Description similarity (if a description was given).

Only active products are searched. Nothing is ever written here: the result is
a suggestion; the user approves it.

Statuses:
  exact      - part number matches exactly after normalization
  auto_fill  - one clear candidate with a very high score, or a correction
               confirmed CORRECTION_AUTO_APPLY_COUNT times
  suggest    - top N candidates for the user to pick from ("Did you mean...?")
  not_found  - nothing scored above MATCH_SUGGEST_THRESHOLD
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any

from rapidfuzz import fuzz
from rapidfuzz.utils import default_process

from app.config import Settings, get_settings
from app.utils import clean_text, normalize_part_number, prefix_variants

log = logging.getLogger("matching")

EXACT, AUTO_FILL, SUGGEST, NOT_FOUND = "exact", "auto_fill", "suggest", "not_found"

_CONFUSABLES = str.maketrans("OI", "01")
# Same folding as the index in migrations/002_matching.sql: translate(x, 'OI', '01')
_SQL_FOLD = "translate(part_number_norm, 'OI', '01')"

# Highest score a non-identical part number can get. Keeps "exact" distinct.
MAX_FUZZY_SCORE = 0.99


@dataclass
class Candidate:
    part_number: str
    part_number_norm: str
    description: str | None
    sku: str | None
    unit: str | None
    score: float
    source: str  # "correction" | "exact" | "part_number" | "description"
    times_confirmed: int | None = None


@dataclass
class MatchResult:
    status: str
    typed_part_number: str | None
    typed_norm: str | None
    match: Candidate | None = None          # filled for exact / auto_fill
    candidates: list[Candidate] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Pure scoring helpers                                                         #
# --------------------------------------------------------------------------- #

def fold_confusables(norm: str) -> str:
    """O->0 and I->1. For fuzzy comparison only."""
    return norm.translate(_CONFUSABLES)


def part_number_score(typed_norm: str, candidate_norm: str) -> float:
    """0..1 similarity of two normalized part numbers.

    1.0 only for identical keys. A difference that is only O/0 or I/1 scores
    MAX_FUZZY_SCORE. Otherwise RapidFuzz ratio on the folded strings.
    """
    if typed_norm == candidate_norm:
        return 1.0
    score = fuzz.ratio(fold_confusables(typed_norm), fold_confusables(candidate_norm)) / 100
    return round(min(score, MAX_FUZZY_SCORE), 4)


def description_score(typed: str, candidate: str | None) -> float:
    if not candidate:
        return 0.0
    return round(fuzz.token_set_ratio(typed, candidate, processor=default_process) / 100, 4)


def decide_status(candidates: list[Candidate], settings: Settings) -> str:
    """Status for a list of fuzzy candidates sorted best first."""
    if not candidates or candidates[0].score < settings.match_suggest_threshold:
        return NOT_FOUND
    best = candidates[0]
    clear_winner = len(candidates) < 2 or best.score - candidates[1].score >= settings.match_ambiguity_margin
    # Description-only matches are never auto-filled: too risky.
    if best.source == "part_number" and best.score >= settings.match_auto_fill_threshold and clear_winner:
        return AUTO_FILL
    return SUGGEST


# --------------------------------------------------------------------------- #
# Database lookups                                                             #
# --------------------------------------------------------------------------- #

_PRODUCT_COLS = "part_number, part_number_norm, description, sku, unit"


def _candidate(row: dict, score: float, source: str, times: int | None = None) -> Candidate:
    return Candidate(row["part_number"], row["part_number_norm"], row["description"], row["sku"], row["unit"],
                     score, source, times)


def _find_correction(cur, client_id: int, typed_norm: str) -> dict | None:
    cur.execute(
        f"""SELECT {', '.join('p.' + c.strip() for c in _PRODUCT_COLS.split(','))}, c.times_confirmed
            FROM corrections c
            JOIN products p ON p.part_number_norm = c.confirmed_part_number AND p.is_active
            WHERE c.client_id = %s AND c.typed_value_norm = %s""",
        (client_id, typed_norm),
    )
    return cur.fetchone()


def _find_exact(cur, typed_norm: str, prefixes: tuple[str, ...] = ()) -> dict | None:
    """Exact key match; VOE24585907 and 24585907 count as the same (PART_NUMBER_PREFIXES)."""
    variants = prefix_variants(typed_norm, prefixes)
    cur.execute(f"""SELECT {_PRODUCT_COLS} FROM products WHERE is_active AND part_number_norm = ANY(%s)
                    ORDER BY part_number_norm = %s DESC LIMIT 1""", (variants, typed_norm))
    return cur.fetchone()


def _fuzzy_part_number(cur, typed_norm: str, settings: Settings, limit: int = 50) -> list[Candidate]:
    cur.execute("SELECT set_config('pg_trgm.similarity_threshold', %s, true)", (str(settings.match_trgm_min_similarity),))
    folded = fold_confusables(typed_norm)
    cur.execute(
        f"""SELECT {_PRODUCT_COLS} FROM products
            WHERE is_active AND {_SQL_FOLD} %% %s
            ORDER BY similarity({_SQL_FOLD}, %s) DESC
            LIMIT %s""",
        (folded, folded, limit),
    )
    return [_candidate(r, part_number_score(typed_norm, r["part_number_norm"]), "part_number") for r in cur.fetchall()]


def _fuzzy_description(cur, description: str, settings: Settings, limit: int = 50) -> list[Candidate]:
    cur.execute("SELECT set_config('pg_trgm.similarity_threshold', %s, true)", (str(settings.match_trgm_min_similarity),))
    cur.execute(
        f"""SELECT {_PRODUCT_COLS} FROM products
            WHERE is_active AND description %% %s
            ORDER BY similarity(description, %s) DESC
            LIMIT %s""",
        (description, description, limit),
    )
    return [_candidate(r, description_score(description, r["description"]), "description") for r in cur.fetchall()]


def _merge(*lists: list[Candidate]) -> list[Candidate]:
    """One entry per product (highest score wins), sorted best first. A product is its SKU: two SKUs
    may share a part number (the same part at two locations)."""
    best: dict[tuple[str, str], Candidate] = {}
    for cands in lists:
        for c in cands:
            key = (c.part_number_norm, (c.sku or "").upper())
            if key not in best or c.score > best[key].score:
                best[key] = c
    return sorted(best.values(), key=lambda c: (-c.score, c.part_number_norm, c.sku or ""))


# --------------------------------------------------------------------------- #
# Public entry point                                                           #
# --------------------------------------------------------------------------- #

def match_part(conn, part_number: str | None = None, description: str | None = None,
               client_id: int | None = None, settings: Settings | None = None) -> MatchResult:
    settings = settings or get_settings()
    typed = clean_text(part_number)
    typed_norm = normalize_part_number(typed)
    description = clean_text(description)
    if typed_norm is None and description is None:
        raise ValueError("Give a part number or a description to match.")

    n = settings.match_max_candidates
    result = MatchResult(status=NOT_FOUND, typed_part_number=typed, typed_norm=typed_norm)

    with conn.cursor() as cur:
        # 1. Saved correction for this client.
        pinned: Candidate | None = None
        if client_id is not None and typed_norm:
            row = _find_correction(cur, client_id, typed_norm)
            if row:
                times = row["times_confirmed"]
                cand = _candidate(row, part_number_score(typed_norm, row["part_number_norm"]), "correction", times)
                if times >= settings.correction_auto_apply_count:
                    result.status, result.match, result.candidates = AUTO_FILL, cand, [cand]
                    return _done(result)
                pinned = cand  # not confirmed enough yet: shown as top suggestion

        # 2. Exact match.
        exact_row = _find_exact(cur, typed_norm, settings.part_number_prefixes) if typed_norm else None
        if exact_row and pinned is None:
            cand = _candidate(exact_row, 1.0, "exact")
            result.status, result.match, result.candidates = EXACT, cand, [cand]
            return _done(result)

        # 3. Fuzzy on part number.
        pn_cands = _fuzzy_part_number(cur, typed_norm, settings) if typed_norm else []
        if exact_row:
            pn_cands = _merge(pn_cands, [_candidate(exact_row, 1.0, "exact")])
        ranked = _merge(pn_cands)

        # 4. Description, unless the part number already gave a clear answer.
        if description and decide_status(ranked, settings) != AUTO_FILL:
            ranked = _merge(pn_cands, _fuzzy_description(cur, description, settings))

    if pinned is not None:
        others = [c for c in ranked if c.part_number_norm != pinned.part_number_norm]
        result.status, result.candidates = SUGGEST, [pinned] + others[: n - 1]
        return _done(result)

    result.status = decide_status(ranked, settings)
    if result.status == AUTO_FILL:
        result.match = ranked[0]
        result.candidates = ranked[:1]
    elif result.status == SUGGEST:
        result.candidates = [c for c in ranked if c.score >= settings.match_suggest_threshold][:n]
    return _done(result)


def _done(result: MatchResult) -> MatchResult:
    log.info("match typed=%r status=%s top=%s", result.typed_part_number, result.status,
             result.candidates[0].part_number_norm if result.candidates else None)
    return result
