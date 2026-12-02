"""The one-time import of the teammate's quotation app export: clean prices only (newest per party + SKU), terms only
where none exist, old quotations read-only (never an AEE/Q number, not in the results); run twice = nothing new."""
import importlib.util
import json
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app import price_list as pl
from app import quotation as qt
from tests.test_orders import products  # noqa: F401  (AE11248 Case1650.Segment, AE11538 M18X65 MM)

spec = importlib.util.spec_from_file_location("imp", Path(__file__).resolve().parent.parent / "scripts" / "import_quotation_app.py")
imp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(imp)

DATA = {
    "parties": ["Knowteq Equipcare LLP"],
    "partyTerms": {"Knowteq Equipcare LLP": {"pay": "45 Days", "del": "Ex Godown", "city": "Durgapur", "email": "", "phone": ""},
                   "New Party PVT LTD": {"pay": "Advance"}},
    "products": [{"sku": "SKU-1001"}],
    "prices": [
        {"party": "Knowteq Equipcare LLP", "sku": "AE11248", "cpart": "KN-1", "part": "Case1650.Segment", "rate": 8000, "status": "Active", "updated": "2026-11-01"},
        {"party": "KNOWTEQ EQUIPCARE LLP", "sku": "AE11248", "cpart": "KN-1", "part": "Case1650.Segment", "rate": 8500, "status": "Active", "updated": "2026-11-20"},
        {"party": "Knowteq Equipcare LLP", "sku": "AE11538", "cpart": "", "part": "", "rate": 0, "status": "Active", "updated": "2026-11-20"},
        {"party": "Knowteq Equipcare LLP", "sku": "AE11538, AE11248", "cpart": "x", "part": "", "rate": 50, "status": "Active", "updated": "2026-11-20"},
        {"party": "Knowteq Equipcare LLP", "sku": "", "cpart": "ZZ", "part": "N/A", "rate": 99, "status": "Active", "updated": "2026-11-20"},
        {"party": "Knowteq Equipcare LLP", "sku": "AE11538", "cpart": "B-1", "part": "", "rate": 70, "status": "Inactive", "updated": "2026-11-20"},
    ],
    "quotes": [{"no": "AEE/ENQ/26-27/7207", "party": "Knowteq Equipcare LLP", "date": "2026-10-26", "valid": "2026-11-05", "status": "Sent",
                "pay": "30 Days", "del": "Ex-works", "disc": 0, "freight": 0, "gstOn": True, "total": 11800, "phone": "", "email": "",
                "lines": [{"sku": "AE11538", "part": "M18X65 MM", "cpart": "BOLT-77", "desc": "Hex Bolt", "make": "UNB", "hsn": "",
                           "qty": 2, "rate": 5000, "stock": 3}, {"sku": "", "part": "N/A", "cpart": "Q-9", "desc": "unknown", "qty": 1, "rate": 0}]}],
    "audit": [],
}


def test_import(db, products, tmp_path, monkeypatch, test_db_url):  # noqa: F811
    db.execute("""INSERT INTO quote_party_terms (party_key, party, pay_terms) VALUES ('NEWPARTY', 'New Party', 'ours')""")
    db.commit()
    f = tmp_path / "quotation-data.json"
    f.write_text(json.dumps(DATA), encoding="utf-8")
    monkeypatch.setattr(imp, "connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    imp.main(str(f), apply=False)
    assert db.execute("SELECT count(*) AS n FROM price_list").fetchone()["n"] == 0           # the dry run saves nothing
    imp.main(str(f), apply=True)
    rows = pl.listing(db, "KNOWTEQ EQUIPCARE LLP")["rows"]
    assert [(r["sku"], r["rate"], r["client_part"], r["source"]) for r in rows] == [("AE11248", 8500, "KN-1", "quotation app import")]
    assert qt.party_info(db, "Knowteq Equipcare")["terms"]["pay_terms"] == "45 Days"
    assert qt.party_info(db, "New Party Pvt Ltd")["terms"]["pay_terms"] == "ours"            # ours is never overwritten
    old = qt.register(db, status="old")["quotations"]
    assert [(q["quote_no"], q["legacy_status"], q["total"], q["items"]) for q in old] == [("AEE/ENQ/26-27/7207", "Sent", 11800, 2)]
    assert qt.register(db)["next_no"].endswith("/001") and qt.stats(db, None)["total"] == 0 and qt.followup_count(db) == 0
    assert qt.client_part_skus(db, "Knowteq Equipcare", ["BOLT-77", "kn 1"]) == {
        "BOLT-77": {"sku": "AE11538", "this_client": True}, "kn 1": {"sku": "AE11248", "this_client": True}}
    raw, _ = qt.pdf(db, old[0]["id"])
    assert raw[:5] == b"%PDF-"
    imp.main(str(f), apply=True)                                                            # again: nothing new
    assert db.execute("SELECT count(*) AS n FROM quotations").fetchone()["n"] == 1
    assert db.execute("SELECT count(*) AS n FROM price_list_log").fetchone()["n"] == 1
