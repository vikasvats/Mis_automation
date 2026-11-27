"""Free email text reader (no AI): tables and typed lines."""

import pytest

from app.text_reader import read_email_text

# THR-02996: our RFQ to a supplier, a table typed in the email (as the Supplier Hub sends it)
RFQ_TABLE = """Dear Sir
Please Quote :-
S.No. | Description | Part No. | Qty. | MAKE | PRICE
1 | BEARING | 06040-06208 | 2 | |
2 | SEAL REAR | 6151-21-4160 | 1 | |
3 | SEAL FRONT | 6151-21-3230 | 1 | |
4 | BOLT | 01010-81225 | 16 | |
8 | COUPLING | 14Z-12-31310 | 2 | |
REGARDS
VAIBHAV GUPTA
( +91-9811378785)
AGARWAL EARTHMOVING ENTERPRISES
111-D , KAMLA NAGAR
DELHI - 110007 , INDIA
TEL :- +91-11-41530735"""


@pytest.fixture
def catalog(db):
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO products (part_number, part_number_norm, sku, description, row_hash) VALUES (%s,%s,%s,%s,'x')",
            [("140-30-16220", "1403016220", "AE3115", "O Ring"), ("06040-06208", "0604006208", "AE77", "Bearing"),
             ("5D9344", "5D9344", "AE88", "Seal")],
        )
    db.commit()
    return db


def rows(ext):
    return [(i.part_number, i.quantity, i.rate) for i in ext.line_items]


PO_PORTAL = """Dear AGARWAL EARTHMOVING ENTERPRISES ,
Please find attached the PO document for
Ivalua Order ID | 339680
SAP Order ID | 3400233539
SAP Supplier Code | 654798
Items are:
Item Description
Item Description: - SPROCKET SEGMENT(47680438)-CASE - Item Price: - 8700.0000000000 - Item Quantity: - 5.0000000000 \
Item Description: - BOLT M18X1.5X60 FULL 10.9(47636548)-CASE - Item Price: - 80.0000000000 - Item Quantity: - 20.0000000000 \
Item Description: - NUT M 18 X 1.5(79074170)-CASE - Item Price: - 35.0000000000 - Item Quantity: - 20.0000000000
Regards,
G R Infraprojects Limited
Click here to validate"""


def test_purchase_order_from_a_portal_with_labelled_items(catalog):
    """THR-03082: three items in "Item Description: - ... Item Price: - ... Item Quantity: - ..." form, one line."""
    ext = read_email_text(catalog, PO_PORTAL)
    assert rows(ext) == [("47680438", 5, 8700), ("47636548", 20, 80), ("79074170", 20, 35)]
    assert ext.line_items[0].description == "SPROCKET SEGMENT - CASE" and ext.line_items[0].amount == 43500
    assert (ext.document_type, ext.invoice_number, ext.company_name) == (
        "purchase_order", "3400233539", "G R Infraprojects Limited")


def test_labelled_items_on_separate_lines(catalog):
    text = "Part No: 5D9344\nDescription: Seal\nQty: 10\nRate: 2.36\n\nPart No: 140-30-16220\nQty: 4\nUnit Price: 250"
    assert rows(read_email_text(catalog, text)) == [("5D9344", 10, 2.36), ("140-30-16220", 4, 250)]


def test_price_without_space_and_percent_are_not_contact_details(catalog):
    """"@2.36" is a price, not an email address; "+18% GST" is not a phone number."""
    ext = read_email_text(catalog, "5D9344 seal 10 pcs @2.36\n140-30-16220 qty 4 rate 250 +18% GST")
    assert rows(ext) == [("5D9344", 10, 2.36), ("140-30-16220", 4, 250)]
    from app.text_reader import _SKIP_LINE

    for line in ["( +91-11-41530735)", "+919811378785", "+91 98113 78785", "contact sales@example.com"]:
        assert _SKIP_LINE.search(line), line  # real contact details are still skipped


def test_letters_d_and_r_with_a_space_are_not_machine_models():
    from app.text_reader import _models, might_have_items

    assert _models("PIN D 20 MM, O RING R 12") == set()
    assert _models("D85ESS-2 and R210 and CAT 320D") == {"D85ESS-2", "R210", "CAT 320D"}
    assert might_have_items("5D9344 10 pcs") and not might_have_items("Noted, thanks. Ph 98113 78785")


def test_table_with_header(catalog):
    ext = read_email_text(catalog, RFQ_TABLE)
    assert rows(ext) == [("06040-06208", 2, None), ("6151-21-4160", 1, None), ("6151-21-3230", 1, None),
                         ("01010-81225", 16, None), ("14Z-12-31310", 2, None)]
    assert ext.line_items[0].description == "BEARING"
    assert not any(i.part_number in ("9811378785", "41530735", "110007") for i in ext.line_items)  # phone / PIN


def test_table_without_header_and_with_prices(catalog):
    ext = read_email_text(catalog, "1 | 5D9344 | SEAL | 10 | 2.36 | 23.60\n2 | 140-30-16220 | O RING | 4 | 250")
    assert rows(ext) == [("5D9344", 10, 2.36), ("140-30-16220", 4, 250)]


@pytest.mark.parametrize("line, expected", [
    ("5D9344 seal 10 pcs @ 2.36", ("5D9344", 10, 2.36)),
    ("Part No 140-30-16220 Qty 2 Rate 250", ("140-30-16220", 2, 250)),
    ("1. 6151-21-4160 SEAL REAR - 3 Nos", ("6151-21-4160", 3, None)),
    ("Need 140-30-16220 x 5 urgently", ("140-30-16220", 5, None)),
    ("06040-06208 bearing price Rs. 1,250.50", ("06040-06208", None, 1250.5)),
])
def test_typed_lines(catalog, line, expected):
    assert rows(read_email_text(catalog, f"Dear sir,\n{line}\nRegards")) == [expected]


def test_signature_and_chatter_are_ignored(catalog):
    text = ("Dear Sir, as discussed on 12/11/2026 please check.\nMob: +91 98113 78785\nGSTIN 07AALPG2743F1ZW\n"
            "Plot 12, Sector 5, Pin 110007\nwww.example.com\nRegards")
    ext = read_email_text(catalog, text)
    assert ext.line_items == []
    assert any("No item lines" in w for w in ext.warnings)


def test_items_without_part_number_and_machine_models(catalog):
    """THR-02874: our RFQ and the supplier's prices, no part numbers; JCB345 is the machine, not a part."""
    rfq = read_email_text(catalog, "DEAR SIR,\nPLZ SEND YOUR BEST PRICE\n1 JCB345 CARRIER ROLLER ASSY 24 NOS.\n"
                                   "2 JCB345 SPROCKET 12 NOS.\nREGARDS")
    assert [(i.part_number, i.description, i.quantity) for i in rfq.line_items] == [
        (None, "JCB345 CARRIER ROLLER ASSY", 24), (None, "JCB345 SPROCKET", 12)]
    reply = read_email_text(catalog, "Hi, Vaibhav,\nPrice as following:\n"
                                     "1 JCB345 CARRIER ROLLER ASSY 24 NOS., USD80.00/pcs, 39KGS;\n"
                                     "2 JCB345 SPROCKET 12 NOS., USD175.50/pcs, 85KGS.\nAlice")
    assert [(i.part_number, i.description, i.quantity, i.rate) for i in reply.line_items] == [
        (None, "JCB345 CARRIER ROLLER ASSY", 24, 80.0), (None, "JCB345 SPROCKET", 12, 175.5)]
    assert reply.currency == "USD"
    # a real part number next to a machine model is still found
    ext = read_email_text(catalog, "PC200-8 track roller 20Y-30-00321 qty 4")
    assert [(i.part_number, i.quantity) for i in ext.line_items] == [("20Y-30-00321", 4)]


def test_known_part_without_qty_is_still_listed(catalog):
    ext = read_email_text(catalog, "Please quote for 5D9344 and 140-30-16220")
    assert {i.part_number for i in ext.line_items} >= {"5D9344"}
