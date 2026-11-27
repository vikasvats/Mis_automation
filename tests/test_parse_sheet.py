from pathlib import Path

import pytest

from app import sheet_import
from app.config import Settings
from app.sheet_import import SheetFormatError, parse_sheet, read_csv_rows

SAMPLE = Path(__file__).parent / "data" / "sample_sheet.csv"

SETTINGS = Settings(
    database_url=None,
    google_sheet_id=None,
    google_credentials_file=None,
    col_part_number="Part Number",
    col_description="Description",
    col_sku="SKU",
    col_unit="Unit",
)


@pytest.fixture
def parsed():
    return parse_sheet(read_csv_rows(SAMPLE), SETTINGS)


def test_valid_products(parsed):
    # Each SKU is a product: a blank part number (row 4) and a repeated one (row 5) are kept.
    assert [p.sku for p in parsed.products] == ["SKU-001", "SKU-002", "SKU-003", "SKU-004", "SKU-005", "SKU-006"]
    assert [p.part_number_norm for p in parsed.products] == ["AB1001", "AB1002", "", "AB1001", "00123", "CD2001A"]
    first = parsed.products[0]
    assert first.part_number == "AB-1001"  # original kept for display
    assert (first.description, first.sku, first.unit) == ("Hex bolt M8x40", "SKU-001", "PCS")
    assert first.row_number == 2
    assert parsed.key_by == "sku" and parsed.errors == []


def test_unmapped_columns_go_to_extra(parsed):
    assert parsed.products[0].extra == {"Brand": "Acme"}
    gasket = next(p for p in parsed.products if p.part_number_norm == "00123")
    assert gasket.extra == {}  # empty cells are not stored


def test_errors_missing_and_duplicate_sku():
    rows = [["Part Number", "Description", "SKU"], ["A-1", "One", "AE1"], ["A-2", "No SKU", ""],
            ["A-3", "Same SKU again", "ae1"], ["A-1", "Same part, other SKU", "AE2"]]
    result = parse_sheet(rows, SETTINGS)
    errors = {e.row_number: e.message for e in result.errors}
    assert errors == {3: "Missing SKU code", 4: "Duplicate SKU 'ae1' (first seen in row 2)"}
    assert [p.sku for p in result.products] == ["AE1", "AE2"]


def test_without_sku_column_the_part_number_is_the_key():
    rows = [["Part Number", "Description"], ["AB-1", "One"], ["", "No part"], ["ab 1", "Again"]]
    result = parse_sheet(rows, SETTINGS)
    assert result.key_by == "part_number" and [p.part_number_norm for p in result.products] == ["AB1"]
    errors = {e.row_number: e.message for e in result.errors}
    assert errors[3] == "Missing part number" and "Duplicate part number" in errors[4] and "row 2" in errors[4]


def test_empty_rows_skipped(parsed):
    assert parsed.empty_rows == 1
    assert all(n != 6 for n, _ in parsed.raw_rows)


def test_headers_case_insensitive_and_short_rows():
    rows = [["part number", "DESCRIPTION", "sku", "unit"], ["X-1", "Thing", "S1"]]
    result = parse_sheet(rows, SETTINGS)
    p = result.products[0]
    assert (p.part_number_norm, p.description, p.sku, p.unit) == ("X1", "Thing", "S1", None)


def test_custom_column_names():
    custom = Settings(database_url=None, google_sheet_id=None, google_credentials_file=None,
                      col_part_number="Item Code", col_description="Name", col_sku="Code", col_unit="UOM")
    rows = [["Item Code", "Name", "Code", "UOM"], ["Z-9", "Pipe", "S9", "M"]]
    p = parse_sheet(rows, custom).products[0]
    assert (p.part_number_norm, p.description, p.sku, p.unit) == ("Z9", "Pipe", "S9", "M")


def test_missing_part_number_column_raises():
    with pytest.raises(SheetFormatError, match="Part number column"):
        parse_sheet([["Name", "SKU"], ["a", "b"]], SETTINGS)


def test_empty_sheet_raises():
    with pytest.raises(SheetFormatError):
        parse_sheet([], SETTINGS)


def test_hash_changes_when_data_changes():
    base = [["Part Number", "Description"], ["A1", "Old"]]
    changed = [["Part Number", "Description"], ["A1", "New"]]
    assert parse_sheet(base, SETTINGS).products[0].row_hash != parse_sheet(changed, SETTINGS).products[0].row_hash


def test_google_scope_is_readonly():
    assert sheet_import.READONLY_SCOPES == ("https://www.googleapis.com/auth/spreadsheets.readonly",)


def test_fetch_without_config_raises_clear_error():
    with pytest.raises(sheet_import.SheetNotConfigured, match="not connected"):
        sheet_import.fetch_sheet_rows(SETTINGS)
