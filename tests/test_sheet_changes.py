"""The Changes tab: what changed in a sheet between two reads, matched by row contents (moved rows are not changes)."""
from datetime import date
from decimal import Decimal

from app import dashboard as d
from app import sheet_changes as sc


def mv(row, sku, qty="2", party="GUPTA AUTO", price=Decimal("610"), direction="In", date_text="25/11/2026"):
    return {"source": "manual", "sheet_row": row, "sku": sku, "direction": direction, "move_date": date(2026, 11, 25),
            "date_text": date_text, "qty": Decimal(qty), "qty_text": qty, "part_number": "P-" + sku, "description": "x", "make": "",
            "ref": "", "party": party, "invoice_no": "", "unit_price": price, "location": ""}


KEY = lambda r: (sc._v(r.get("sku")), sc._v(r.get("direction")), sc._v(r.get("date_text")))  # noqa: E731


def test_diff_moved_edited_removed_added():
    old = [mv(2, "AE1"), mv(3, "AE2"), mv(4, "AE3"), mv(5, "AE4")]
    # row 3 (AE2) deleted: AE3 / AE4 move up (not changes); AE4's qty edited; AE5 added at the end
    new = [mv(2, "AE1"), mv(3, "AE3"), mv(4, "AE4", qty="5"), mv(5, "AE5")]
    got = sc.diff(old, new, sc.MOVE_CMP, KEY)
    kinds = sorted((x["kind"], (x["new"] or x["old"])["sku"]) for x in got)
    assert kinds == [("added", "AE5"), ("changed", "AE4"), ("removed", "AE2")]
    ch = next(x for x in got if x["kind"] == "changed")
    assert ch["fields"] == [("Qty", "2", "5")]
    assert sc.diff(old, list(reversed(old)), sc.MOVE_CMP, KEY) == []           # sorted differently: nothing changed


def test_numbers_as_the_copy_stores_them():
    assert sc.diff([mv(2, "AE1", price=Decimal("12.35"))], [mv(2, "AE1", price=Decimal("12.345"))], sc.MOVE_CMP, KEY) == []
    assert sc.diff([mv(2, "AE1", price=Decimal("1950.00"))], [mv(2, "AE1", price=Decimal("1950"))], sc.MOVE_CMP, KEY) == []


def test_recorded_on_each_read(db):
    old = [mv(2, "AE1"), mv(3, "AE2")]
    d._replace(db, "stock_moves", d.MOVE_FIELDS, old)          # the first copy: nothing to compare with

    def read(rows):
        def changes(conn):
            o = conn.execute(f"SELECT {', '.join(d.MOVE_FIELDS)} FROM stock_moves").fetchall()
            sc.record(conn, "In/Out (Manual)1", o, rows)
        d._replace(db, "stock_moves", d.MOVE_FIELDS, rows, changes)
    read([mv(2, "AE1", party="GUPTA AUTOS")])                    # AE2 removed, AE1's party changed
    got = db.execute("SELECT kind, sku, summary, sheet_row FROM sheet_changes ORDER BY kind").fetchall()
    assert [(g["kind"], g["sku"]) for g in got] == [("changed", "AE1"), ("removed", "AE2")]
    assert got[0]["summary"] == "Party (K): GUPTA AUTO → GUPTA AUTOS" and got[1]["sheet_row"] == 3
    read([mv(2, "AE1", party="GUPTA AUTOS")])                    # the same again: nothing new
    assert db.execute("SELECT count(*) AS n FROM sheet_changes").fetchone()["n"] == 2


def test_sheets_page_tabs(db):
    from app import sheets_view as sv
    d._replace(db, "stock_moves", d.MOVE_FIELDS, [mv(2, "AE1"), mv(3, "AE2", direction="Out", party="KAPOOR"), mv(4, "AE3", price=Decimal("99"))])
    c = sv.counts(db)
    assert (c["lp"], c["pick"], c["changes"]) == (2, 1, 0)
    r = sv.rows(db, "lp", sort="price", direction="asc")
    assert [x["sku"] for x in r["rows"]] == ["AE3", "AE1"] and r["rows"][0]["value"] == 198 and r["rows"][0]["date"] == "25/11/2026"
    assert sv.rows(db, "lp", q="ae3")["total"] == 1 and sv.rows(db, "pick", filters={"party": "kap"})["total"] == 1
    assert sv.rows(db, "lp", filters={"no_such_column": "x"})["total"] == 2          # unknown filters are ignored
    raw, name = sv.export_xlsx(db, "lp")
    assert raw[:2] == b"PK" and name.startswith("Local_Purchase")
    import pytest
    with pytest.raises(sv.SheetsError):
        sv.rows(db, "nope")


def test_lookup_columns_and_a_failing_log(db):
    # Description / Part No of In/Out rows follow the item list: a new description there is not a change of the row
    old, new = [mv(2, "AE1")], [dict(mv(2, "AE1"), description="NEW NAME", part_number="P-NEW")]
    assert sc.diff(old, new, sc.MOVE_CMP, KEY) == []
    # noting the changes fails: the copy is replaced all the same
    d._replace(db, "stock_moves", d.MOVE_FIELDS, [mv(2, "AE1")])

    def broken(conn):
        conn.execute("SELECT * FROM no_such_table")
    d._replace(db, "stock_moves", d.MOVE_FIELDS, [mv(2, "AE1"), mv(3, "AE9")], broken)
    assert db.execute("SELECT count(*) AS n FROM stock_moves").fetchone()["n"] == 2
