"""Pure scoring tests (no database)."""

import pytest

from app.config import Settings
from app.matching import (AUTO_FILL, MAX_FUZZY_SCORE, NOT_FOUND, SUGGEST, Candidate, decide_status,
                          description_score, fold_confusables, part_number_score)

S = Settings(match_auto_fill_threshold=0.97, match_suggest_threshold=0.6, match_ambiguity_margin=0.03)


def cand(norm, score, source="part_number"):
    return Candidate(norm, norm, None, None, None, score, source)


def test_fold_only_o_and_i():
    assert fold_confusables("OIL10") == "01L10"


def test_identical_scores_one():
    assert part_number_score("AB1234", "AB1234") == 1.0


def test_confusable_only_difference_scores_just_below_exact():
    assert part_number_score("CDO1OO", "CD0100") == MAX_FUZZY_SCORE
    assert part_number_score("AB1I", "AB11") == MAX_FUZZY_SCORE


def test_one_digit_different_is_not_auto_fill_level():
    score = part_number_score("AB1236", "AB1234")
    assert S.match_suggest_threshold <= score < S.match_auto_fill_threshold


def test_description_score_ignores_case_and_word_order():
    assert description_score("BOLT hex m8x40", "Hex bolt M8x40") == 1.0
    assert description_score("anything", None) == 0.0


def test_decide_status():
    assert decide_status([], S) == NOT_FOUND
    assert decide_status([cand("A", 0.5)], S) == NOT_FOUND
    assert decide_status([cand("A", 0.8)], S) == SUGGEST
    assert decide_status([cand("A", 0.99), cand("B", 0.7)], S) == AUTO_FILL


def test_ambiguous_top_two_is_not_auto_filled():
    assert decide_status([cand("A", 0.99), cand("B", 0.98)], S) == SUGGEST


def test_description_match_never_auto_fills():
    assert decide_status([cand("A", 1.0, "description")], S) == SUGGEST


def test_invalid_thresholds_rejected():
    with pytest.raises(ValueError):
        Settings(match_auto_fill_threshold=0.5, match_suggest_threshold=0.8)
