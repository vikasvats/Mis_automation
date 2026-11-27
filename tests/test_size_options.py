"""A document line whose OEM number isn't in the list also gets the products named by the bolt size
in its description (Megha PO 5800013135: 'BOLT M16X75-G10.9 - 1316/3717Z' -> AE11522 M16X75 MM)."""
from psycopg.types.json import Jsonb

from app.extraction import InvoiceExtraction, LineItem, match_extraction, size_queries


def test_size_queries():
    assert size_queries("BOLT M16X75-G10.9 - 1316/3717Z") == ["M16X75"]
    assert size_queries("Bolt M20 x 50MM", "M20X50MM") == ["M20X50"]
    assert size_queries("ROLLER LOWER ASSY - 335/C2564", None) == []
    assert size_queries("SCREW M8X1.25X20") == ["M8X1.25"]


def doc(*items):
    return InvoiceExtraction(document_type="purchase_order", company_name=None, buyer_name=None, invoice_number=None,
                             invoice_date=None, currency=None, total_amount=None, warnings=[],
                             line_items=[LineItem(part_number=p, description=d, quantity=1, unit="NOS", rate=1, amount=1)
                                         for p, d in items])


def test_bolt_size_offered_when_oem_number_unknown(db):
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) VALUES "
               "('M16X75 MM', 'M16X75MM', 'AE11522', 'Bolt', '{}', 'x'), "
               "('M16X50 MM', 'M16X50MM', 'AE11512', 'Bolt', %s, 'x'), "
               "('JS-145.Upper Roller.Imp', 'JS145UPPERROLLERIMP', 'AE9803', 'Upper Roller', %s, 'x')",
               (Jsonb({"REPL. NO.": "1316/3712Z"}), Jsonb({"REPL. NO.": "335/C2564"})))
    db.commit()
    out = match_extraction(db, doc(("1316/3717Z", "BOLT M16X75-G10.9 - 1316/3717Z"),
                                   ("335/C2564", "ROLLER LOWER ASSY - 335/C2564 M16X75")))
    bolt, roller = out["lines"]
    assert bolt["status"] == "did_you_mean"
    first = bolt["results"][0]
    assert (first["sku"], first["matched_by"], first["size_match"]) == ("AE11522", "size in description", "M16X75")
    assert not any(r["is_exact"] for r in bolt["results"])
    # found exactly by its part number: nothing is added
    assert roller["status"] == "found" and [r["sku"] for r in roller["results"]] == ["AE9803"]
