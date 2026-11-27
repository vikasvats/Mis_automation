"""The Weight box is pre-filled with the latest known weight of the product (kg per piece)."""
from datetime import date

from psycopg.types.json import Jsonb

from app import imports


def test_latest_weight_from_history_and_saved_entries(db):
    pid = db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                     "VALUES ('1U3352RC', '1U3352RC', 'AE4347', 'Tooth', '{}', 'x') RETURNING id").fetchone()["id"]
    other = db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                       "VALUES ('X1', 'X1', 'AE1', 'Thing', '{}', 'x') RETURNING id").fetchone()["id"]
    rows = [("FY2025-26 register", 2, pid, 7, date(2025, 2, 10), "GZ-1"),
            ("FY2025-26 register", 3, pid, 100, date(2025, 3, 1), "GZ-2"),     # newer
            ("FY2025-26 register", 4, other, None, date(2025, 3, 1), "GZ-2")]  # no weight
    with db.cursor() as cur:
        cur.executemany("INSERT INTO import_history (source, source_row, raw, product_id, weight_kg, invoice_date, invoice_no, "
                        "supplier) VALUES (%s, %s, %s, %s, %s, %s, %s, 'LUOYANG')",
                        [(s, n, Jsonb({}), p, w, d, i) for s, n, p, w, d, i in rows])
    db.commit()
    got = imports.last_weights(db, [pid, other, 999])
    assert got == {pid: {"weight": "100", "date": "2025-03-01", "invoice_no": "GZ-2", "supplier": "LUOYANG",
                         "source": "FY2025-26 register"}}
    # a newer entry saved from the platform wins
    e = db.execute("INSERT INTO import_entries (request_id, status, party, invoice_no, invoice_date, eway_bill, sent_at) "
                   "VALUES (gen_random_uuid(), 'sent', 'LUOYANG', 'NEW-1', '2026-11-01', 'N/A', now()) RETURNING id").fetchone()["id"]
    db.execute("INSERT INTO import_lines (entry_id, line_no, product_id, sku, received_date, quantity, unit_price, currency, weight) "
               "VALUES (%s, 1, %s, 'AE4347', '2026-11-20', 10, 7.5, 'USD', 6.85)", (e, pid))
    db.commit()
    assert imports.last_weights(db, [pid])[pid]["weight"] == "6.85"
    assert imports.last_weights(db, []) == {}
