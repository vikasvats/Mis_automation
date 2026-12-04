"""Edit history as actions: one card per Save, who / what in words / where / the result (and who undid it)."""
import uuid

from app import bom_change as bc, sheet_edit
from app.edit_story import actions
from tests.test_bom import items, product  # noqa: F401
from tests.test_bom_sheet_write import ADMIN, setup  # noqa: F401


def test_bom_write_and_undo_told_in_words(setup):  # noqa: F811
    db, sheet = setup
    db.execute("INSERT INTO users (username, full_name, role, password_hash) VALUES ('ramesh', 'Ramesh K', 'staff', 'x')")
    db.execute("INSERT INTO activity_log (username, method, path, status, ip) VALUES ('ramesh', 'POST', '/bom/changes/1/write', 200, '192.168.1.40')")
    db.commit()
    c = bc.save(db, {"parent_sku": "AE11322", "lines": [{"sku": "AE2511", "qty": 3}, {"sku": "AE703", "qty": 1}]}, "ramesh")
    bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    (a,) = actions(db)["actions"]
    assert (a["kind"], a["full_name"], a["role"], a["ip"], a["status"]) == ("bom", "Ramesh K", "staff", "192.168.1.40", "saved")
    assert a["title"] == "changed the BOM AE11322 in the BOM sheet"
    assert a["lines"][0] == "AE11322 (D85ESS.TT KIT.ITR) = 3 × AE2511 (07155-00820) + 1 × AE703 (1903523)"
    assert "Old rows of this BOM cleared in the Raw tab: 2–3" in a["lines"]
    assert a["where"] == "BOM sheet: Raw rows 2–3, 7–8 · Raw Material row 4"
    assert {x["label"] for x in a["cells"]} >= {"Used In FG", "Item Name", "Quantity", "SKU", "Unit"} and a["can_undo"]
    rid = db.execute("SELECT apply_request FROM bom_changes WHERE id = %s", (c["id"],)).fetchone()["apply_request"]
    sheet_edit.undo(db, str(rid), ADMIN, None, None)
    undo, orig = actions(db)["actions"]
    assert undo["title"] == "took back the BOM AE11322 from the BOM sheet" and undo["undo"] and undo["undid"] == str(rid)
    assert orig["undone"]["username"] == "boss" and not orig["can_undo"]
    # filters
    assert len(actions(db, kind="order")["actions"]) == 0 and len(actions(db, kind="bom")["actions"]) == 2
    assert len(actions(db, who="ramesh")["actions"]) == 1 and len(actions(db, ref="ae11322")["actions"]) == 2
    assert len(actions(db, q="Ramesh")["actions"]) == 1 and len(actions(db, days=1)["actions"]) == 2
    assert {p["username"] for p in actions(db)["people"]} == {"ramesh", "boss"}


def test_order_change_told_per_item(db):
    rid = uuid.uuid4()
    db.execute("""INSERT INTO order_log_lines (sheet_row, order_number, order_date, customer, po_number, sku, ordered_qty, unit_price,
                  description) VALUES (4225, 'AEE/ORD/748', now(), 'GRN', 'PO1', 'AE1873', 10, 1500, 'Belt - Loose')""")
    for col, field, old, new in (("H", "sku", "AE1872", "AE1873"), ("L", "qty", "5", "10"), ("M", "unit_price", "3000", "1500"),
                                 ("O", "status", "", "CANCELLED by x on 04/12/2026")):
        db.execute("""INSERT INTO sheet_edits (username, request_id, tab, sheet_row, col, field, ref, sku, old_value, new_value, status)
                      VALUES ('admin', %s, 'Order_Log', 4225, %s, %s, 'AEE/ORD/748', 'AE1872', %s, %s, 'written')""", (rid, col, field, old, new))
    db.execute("""INSERT INTO sheet_edits (username, request_id, tab, sheet_row, col, field, ref, sku, old_value, new_value, status, reason)
                  VALUES ('admin', %s, 'Order_Log', 0, '', 'added', 'AEE/ORD/748', 'AE9', '', 'AE9 x 2 @ 100', 'failed', 'refused')""",
               (uuid.uuid4(),))
    db.commit()
    failed, a = actions(db)["actions"]
    assert a["title"] == "changed order AEE/ORD/748"           # cancelled AND changed: not "cancelled items" only
    assert a["lines"] == ["Item AE1873 (Belt - Loose): cancelled this item · SKU AE1872 → AE1873 · Qty 5 → 10 · Price ₹3,000 → ₹1,500"]
    assert a["where"] == "Order_Log row 4225"
    assert (failed["title"], failed["status"], failed["reason"]) == ("added items to order AEE/ORD/748", "not_saved", "refused")
    assert failed["lines"] == ["Added item AE9 x 2 @ 100"] and not failed["can_undo"]
