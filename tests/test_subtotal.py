"""Products total before tax, read from the bill's text (free reader)."""
import pytest

from app.pdf_reader import find_subtotal, find_total


@pytest.mark.parametrize("lines, expected", [
    (["Sub Total 1,25,400.00", "CGST 9% 11,286.00", "SGST 9% 11,286.00", "Grand Total 1,47,972.00"], 125400.0),
    (["Total Taxable Value : 52,000.00", "IGST 18% 9,360.00", "Total Amount 61,360.00"], 52000.0),
    (["Basic Amount Rs. 8,700.00", "Freight 500.00"], 8700.0),
    (["SubTotal: 99.50"], 99.5),
    (["Grand Total 1,000.00"], None),                       # no subtotal printed: user types it
    (["HSN/SAC Taxable Value CGST Rate Amount"], None),      # a header with no number
])
def test_find_subtotal(lines, expected):
    assert find_subtotal(lines) == expected


def test_grand_total_is_not_the_subtotal():
    lines = ["Sub Total 1,25,400.00", "Grand Total 1,47,972.00"]
    assert find_total(lines) == 147972.0 and find_subtotal(lines) == 125400.0
