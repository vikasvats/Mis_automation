import pytest

from app.utils import normalize_part_number, row_hash


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("AB-1234", "AB1234"),
        (" ab 12 34 ", "AB1234"),
        ("ab.12/34", "AB1234"),
        ("ab_12\\34", "AB1234"),
        ("AB–1234", "AB1234"),       # en dash
        ("AB 1234", "AB1234"),       # non-breaking space
        ("ＡＢ-1234", "AB1234"),  # full-width letters
        ("00123", "00123"),               # leading zeros kept
        (12345, "12345"),                 # numbers from sheet
    ],
)
def test_normalize(raw, expected):
    assert normalize_part_number(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", " - / . "])
def test_normalize_empty_returns_none(raw):
    assert normalize_part_number(raw) is None


def test_no_o0_or_i1_substitution_in_stored_key():
    # O/0 and I/1 confusion is handled only in fuzzy matching (step 2).
    assert normalize_part_number("AB-O1I") == "ABO1I"
    assert normalize_part_number("AB-O1I") != normalize_part_number("AB-011")


def test_normalize_is_idempotent():
    once = normalize_part_number(" x-12.a ")
    assert normalize_part_number(once) == once


def test_row_hash_stable_and_sensitive():
    a = {"part_number": "A1", "sku": "S", "extra": {"x": "1", "y": "2"}}
    b = {"extra": {"y": "2", "x": "1"}, "sku": "S", "part_number": "A1"}
    assert row_hash(a) == row_hash(b)
    assert row_hash(a) != row_hash({**a, "sku": "T"})
