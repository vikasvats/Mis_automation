"""Saved BOMs written into the BOM sheet through its script (BomApi.gs; the user's decision 2026-12-04, option a):
the sheet read first, old rows of a changed BOM cleared, rows appended, every cell in the Edit history, Undo."""
import pytest

from app import bom, bom_change as bc, sheet_edit
from app.bom_sheet import BomSheetNoAnswer
from tests.test_bom import RAW_HEAD, ROWS, items, product  # noqa: F401  (items = the fixture)

ADMIN = {"username": "boss", "full_name": "", "role": "admin"}


def _s(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _same(a, b):
    x, y = _s(a).strip().upper(), _s(b).strip().upper()
    if x == y:
        return True
    try:
        return abs(float(x) - float(y)) < 1e-9
    except ValueError:
        return False


class FakeBomSheet:
    """The BomApi.gs rules, in memory: Raw A-F (G, H empty), FG / Raw Material column B (+ D unit)."""

    def __init__(self, rows, fg=(), rm=()):
        self.raw = {i + 2: [_s(v) for v in r[:6]] for i, r in enumerate(rows)}
        self.fg = list(fg)
        self.rm = [[s, "Nos"] for s in rm]
        self.done = {}
        self.before_apply = None     # a hook: someone changes the sheet meanwhile
        self.lose_answer = 0         # answers lost (the write still happens)

    def last(self):
        return max([r for r, v in self.raw.items() if v[0].strip() or v[2].strip()], default=1)

    def read(self):
        return {"status": "ok", "header": RAW_HEAD, "first_row": 2, "fg": list(self.fg), "rm": [x[0] for x in self.rm],
                "rows": [self.raw.get(r, [""] * 6) + ["", ""] for r in range(2, self.last() + 1)]}

    def apply(self, rid, plan):
        if rid in self.done:
            res = self.done[rid]
        else:
            if self.before_apply:
                self.before_apply(self)
                self.before_apply = None
            bad = []
            for c in plan["clear"]:
                v = self.raw.get(c["row"], [""] * 6)
                for col, i in (("A", 0), ("C", 2), ("F", 5)):
                    if not _same(v[i], c["expect"][col]):
                        bad.append(f"Raw row {c['row']} column {col}")
            clear_rows = {c["row"] for c in plan["clear"]}
            for r, v in self.raw.items():
                if r not in clear_rows and v[1].upper() == plan["parent_sku"] and v[0]:
                    bad.append(f"Raw row {r} already has {plan['parent_sku']}")
            if plan["start_row"] <= self.last():
                bad.append("start row not empty")
            if bad:
                return {"status": "changed", "mismatches": bad}
            cells = []
            for r in sorted(clear_rows):
                for i in range(6):
                    if self.raw[r][i]:
                        cells.append({"tab": "Raw", "row": r, "col": "ABCDEF"[i], "old": self.raw[r][i], "new": ""})
                        self.raw[r][i] = ""
            for k, row in enumerate(plan["rows"]):
                r = plan["start_row"] + k
                self.raw[r] = [_s(x) for x in row]
                cells += [{"tab": "Raw", "row": r, "col": "ABCDEF"[i], "old": "", "new": _s(row[i])} for i in range(6)]
            if plan["fg_sku"] not in self.fg:
                self.fg.append(plan["fg_sku"])
                cells.append({"tab": "FG", "row": len(self.fg) + 1, "col": "B", "old": "", "new": plan["fg_sku"]})
            for sku, unit in plan["rm"]:
                if sku not in [x[0] for x in self.rm]:
                    self.rm.append([sku, unit])
                    cells.append({"tab": "Raw Material", "row": len(self.rm) + 1, "col": "B", "old": "", "new": sku})
            res = self.done[rid] = {"status": "ok", "first_row": plan["start_row"], "rows": len(plan["rows"]), "cells": cells}
        if self.lose_answer:
            self.lose_answer -= 1
            raise BomSheetNoAnswer("timed out")
        return res

    def edit(self, rid, cells):
        for c in cells:
            if c["tab"] != "Raw":
                continue      # FG / Raw Material: not kept cell by cell here
            if not _same(self.raw[c["row"]]["ABCDEF".index(c["col"])], c["expect"]):
                return {"status": "changed", "mismatches": [f"{c['tab']} row {c['row']} column {c['col']}"]}
        for c in cells:
            if c["tab"] == "Raw":
                self.raw[c["row"]]["ABCDEF".index(c["col"])] = c["set"]
        return {"status": "ok", "cells": len(cells)}


@pytest.fixture
def setup(items, monkeypatch):  # noqa: F811
    product(items, "AE900", "PC-210.Track Group.NEW", "Track Group", "DCF")
    items.commit()
    sheet = FakeBomSheet(ROWS, fg=["AE11322"], rm=["AE2511", "AE3590"])
    bom.read_from_sheet(items, sheet, "boss")
    monkeypatch.setattr("app.bom_sheet.get_bom_sheet", lambda: sheet)
    return items, sheet


def test_read_the_sheet_and_unchanged_reads_store_nothing(setup):
    db, sheet = setup
    assert bom.parent_skus(db) == ["AE11322"]
    n = db.execute("SELECT count(*) n FROM bom_imports").fetchone()["n"]
    assert bom.read_from_sheet(db, sheet)["unchanged"] is True
    assert db.execute("SELECT count(*) n FROM bom_imports").fetchone()["n"] == n
    assert db.execute("SELECT last_row FROM bom_imports ORDER BY id DESC LIMIT 1").fetchone()["last_row"] == 6


def test_new_bom_is_written_and_counts_at_once(setup):
    db, sheet = setup
    c = bc.save(db, {"parent_sku": "AE900", "lines": [{"sku": "AE2511", "qty": 2}, {"sku": "AE703", "qty": "0.5"}]}, "ramesh")
    d = bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    assert (d["status"], d["applied_by"], d["apply_rows"]) == ("in_sheet", "ramesh", "7–8")
    assert sheet.raw[7] == ["PC-210.Track Group.NEW", "AE900", "07155-00820", "AE2511", "Nos", "2"]
    assert sheet.raw[8][3:] == ["AE703", "Nos", "0.5"]
    assert "AE900" in sheet.fg and "AE703" in [x[0] for x in sheet.rm]
    assert "AE900" in bom.parent_skus(db)                                   # Make kit can use it now
    h = sheet_edit.history(db, tab="BOM")
    assert {x["tab"] for x in h} == {"BOM Raw", "BOM FG", "BOM Raw Material"} and all(x["can_undo"] for x in h)
    assert [x["action"] for x in d["history"]] == ["created", "written to the sheet", "in the sheet"]
    # pressing again: nothing written again
    assert bc.write_to_sheet(db, sheet, c["id"], "ramesh")["status"] == "in_sheet"
    assert len(sheet_edit.history(db, tab="BOM")) == len(h)


def test_changed_bom_clears_its_old_rows_and_undo_puts_them_back(setup):
    db, sheet = setup
    c = bc.save(db, {"parent_sku": "AE11322", "lines": [{"sku": "AE2511", "qty": 3}, {"sku": "AE703", "qty": 1}]}, "ramesh")
    d = bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    assert d["status"] == "in_sheet"
    assert sheet.raw[2] == [""] * 6 and sheet.raw[3] == [""] * 6               # old rows cleared, not deleted
    assert sheet.raw[7][:4] == ["D85ESS.TT KIT.ITR", "AE11322", "07155-00820", "AE2511"] and sheet.raw[7][5] == "3"
    kids = {ch["sku"]: ch["qty"] for p in bom.parents(db) if p["sku"] == "AE11322" for ch in p["children"]}
    assert kids == {"AE2511": 3.0, "AE703": 1.0}
    # undo from the Edit history: the old rows back, the new ones empty, the change cancelled, the old BOM back
    rid = db.execute("SELECT apply_request FROM bom_changes WHERE id = %s", (c["id"],)).fetchone()["apply_request"]
    assert sheet_edit.undo(db, str(rid), ADMIN, None, None)["tab"] == "BOM"
    assert sheet.raw[2][:4] == ["D85ESS.TT KIT.ITR", "AE11322", "07155-00820", "AE2511"] and sheet.raw[7] == [""] * 6
    assert bc.describe(db, c["id"])["status"] == "cancelled"
    kids = {ch["sku"]: ch["qty"] for p in bom.parents(db) if p["sku"] == "AE11322" for ch in p["children"]}
    assert kids == {"AE2511": 2.0, "AE3590": 1.0}


def test_sheet_changed_meanwhile_writes_nothing(setup):
    db, sheet = setup
    c = bc.save(db, {"parent_sku": "AE11322", "lines": [{"sku": "AE2511", "qty": 5}]}, "ramesh")

    def typed(s):           # someone changes the old row's quantity after the platform read the sheet
        s.raw[2][5] = "9"
    sheet.before_apply = typed
    with pytest.raises(bc.ChangeError, match="changed meanwhile"):
        bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    w = db.execute("SELECT apply_request, apply_error, status FROM bom_changes WHERE id = %s", (c["id"],)).fetchone()
    assert w["apply_request"] is None and "Raw row 2" in w["apply_error"] and w["status"] == "waiting"
    assert sheet.raw.get(7) is None                                            # nothing appended
    # pressed again: the sheet is read again and it is written
    assert bc.write_to_sheet(db, sheet, c["id"], "ramesh")["status"] == "in_sheet"


def test_lost_answer_then_retry_is_written_once(setup):
    db, sheet = setup
    c = bc.save(db, {"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 4}]}, "ramesh")
    sheet.lose_answer = 1
    with pytest.raises(bc.ChangeError, match="never written twice"):
        bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    assert sheet.raw[7][3] == "AE703"                                          # it was written
    d = bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    assert d["status"] == "in_sheet" and 8 not in sheet.raw                    # not written twice
    rid = db.execute("SELECT apply_request FROM bom_changes WHERE id = %s", (c["id"],)).fetchone()["apply_request"]
    assert db.execute("SELECT count(*) n FROM sheet_edits WHERE request_id = %s", (rid,)).fetchone()["n"] == 8


def test_api(setup, monkeypatch):
    import contextlib

    import app.db
    from fastapi.testclient import TestClient

    from app import api
    db, sheet = setup
    monkeypatch.setattr(app.db, "connect", lambda: contextlib.nullcontext(db))
    monkeypatch.setattr(api, "connect", lambda: contextlib.nullcontext(db))
    monkeypatch.setattr("app.bom_sheet.get_settings", lambda: type("S", (), {"bom_script_url": "x", "bom_script_token": None})())
    c = TestClient(api.app)
    assert c.post("/bom/read").status_code == 200
    cid = c.post("/bom/changes", json={"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 1}]}).json()["id"]
    r = c.post(f"/bom/changes/{cid}/write")
    assert r.status_code == 200 and r.json()["status"] == "in_sheet"
    assert c.get("/bom").json()["sheet_connected"] is True
