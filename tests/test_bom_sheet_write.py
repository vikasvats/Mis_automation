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
    """The BOM sheet and the BomApi.gs rules, in memory. Raw: only A, C, F are typed; B, D, E are the sheet's column
    formulas (B = the SKU of the first FG row with that name, D / E = of the first Raw Material row). FG / Raw Material:
    column B (+ D unit) typed, column A = the ITEM LIST part no. of that SKU (names)."""

    def __init__(self, rows, fg=(), rm=(), names=None):
        self.raw = {i + 2: [_s(r[0]), _s(r[2]), _s(r[5])] for i, r in enumerate(rows)}   # A, C, F typed
        self.fg = {i + 2: s for i, s in enumerate(fg)}
        self.rm = {i + 2: [s, "Nos"] for i, s in enumerate(rm)}
        self.names = names or {}
        self.done = {}
        self.before_apply = None     # a hook: someone changes the sheet meanwhile
        self.lose_answer = 0         # answers lost (the write still happens)

    def _name(self, sku):
        return self.names.get(sku, "SKU Not Found") if sku else ""

    def _first(self, tab, name):
        """The SKU of the first row of FG / Raw Material whose name is this one (what VLOOKUP gives)."""
        for r in sorted(tab):
            sku = tab[r] if isinstance(tab[r], str) else tab[r][0]
            if sku and self._name(sku).upper() == name.strip().upper():
                return r, sku
        return None, None

    def shown(self, row):
        a, c, f = self.raw.get(row, ["", "", ""])
        b = (self._first(self.fg, a)[1] or "#N/A") if a else ""
        r, d = self._first(self.rm, c) if c else (None, "")
        return [a, b, c, d if c else "", (self.rm[r][1] if r else "#N/A") if c else "", f, "", ""]

    def last(self):
        return max([r for r, v in self.raw.items() if v[0].strip() or v[1].strip()], default=1)

    def read(self):
        return {"status": "ok", "header": RAW_HEAD, "first_row": 2,
                "fg": [s for s in self.fg.values() if s], "rm": [x[0] for x in self.rm.values() if x[0]],
                "rows": [self.shown(r) for r in range(2, self.last() + 1)]}

    def apply(self, rid, plan):
        if rid in self.done:
            res = self.done[rid]
        else:
            if self.before_apply:
                self.before_apply(self)
                self.before_apply = None
            bad, problems = [], []
            for c in plan["clear"]:
                v = self.raw.get(c["row"], ["", "", ""])
                for col, i in (("A", 0), ("C", 1), ("F", 2)):
                    if not _same(v[i], c["expect"][col]):
                        bad.append(f"Raw row {c['row']} column {col}")
            clear_rows = {c["row"] for c in plan["clear"]}
            for r in self.raw:
                sh = self.shown(r)
                if r not in clear_rows and sh[0] and sh[1].upper() == plan["parent_sku"]:
                    bad.append(f"Raw row {r} already has {plan['parent_sku']}")
            if plan["start_row"] <= self.last():
                bad.append("start row not empty")
            if bad:
                return {"status": "changed", "mismatches": bad}
            pname = self._name(plan["parent_sku"]) if plan["parent_sku"] in self.fg.values() else plan["parent_name"]
            first = self._first(self.fg, pname)[1]
            if first and first != plan["parent_sku"]:
                problems.append(f"In the FG tab, {first} has the same name")
            kids = []
            for k in plan["children"]:
                inrm = k["sku"] in [x[0] for x in self.rm.values()]
                name = self._name(k["sku"]) if inrm else k["name"]
                first = self._first(self.rm, name)[1]
                if first and first != k["sku"]:
                    problems.append(f"In the Raw Material tab, {first} has the same name \"{name}\" as {k['sku']}")
                kids.append((k, name, inrm))
            if problems:
                return {"status": "problem", "problems": problems}
            cells = []
            for r in sorted(clear_rows):
                for i, col in enumerate("ACF"):
                    if self.raw[r][i]:
                        cells.append({"tab": "Raw", "row": r, "col": col, "old": self.raw[r][i], "new": ""})
                        self.raw[r][i] = ""
            for n, (k, name, _) in enumerate(kids):
                r = plan["start_row"] + n
                self.raw[r] = [pname, name, _s(k["qty"])]
                cells += [{"tab": "Raw", "row": r, "col": col, "old": "", "new": v} for col, v in zip("ACF", self.raw[r])]
            if plan["parent_sku"] not in self.fg.values():
                r = max(self.fg, default=1) + 1
                self.fg[r] = plan["parent_sku"]
                cells.append({"tab": "FG", "row": r, "col": "B", "old": "", "new": plan["parent_sku"]})
            for k, name, inrm in kids:
                if not inrm:
                    r = max(self.rm, default=1) + 1
                    self.rm[r] = [k["sku"], k["unit"]]
                    cells += [{"tab": "Raw Material", "row": r, "col": "B", "old": "", "new": k["sku"]},
                              {"tab": "Raw Material", "row": r, "col": "D", "old": "", "new": k["unit"]}]
            res = self.done[rid] = {"status": "ok", "first_row": plan["start_row"], "rows": len(kids), "cells": cells}
        if self.lose_answer:
            self.lose_answer -= 1
            raise BomSheetNoAnswer("timed out")
        return res

    def _cell(self, tab, row, col):
        if tab == "Raw":
            return self.raw.setdefault(row, ["", "", ""]), "ACF".index(col)
        if tab == "FG":
            return None, None
        return self.rm.setdefault(row, ["", ""]), {"B": 0, "D": 1}[col]

    def edit(self, rid, cells):
        for c in cells:
            if c["tab"] == "FG":
                now = self.fg.get(c["row"], "")
            else:
                ref, i = self._cell(c["tab"], c["row"], c["col"])
                now = ref[i]
            if not _same(now, c["expect"]):
                return {"status": "changed", "mismatches": [f"{c['tab']} row {c['row']} column {c['col']}"]}
        for c in cells:
            if c["tab"] == "FG":
                self.fg[c["row"]] = c["set"]
            else:
                ref, i = self._cell(c["tab"], c["row"], c["col"])
                ref[i] = c["set"]
        return {"status": "ok", "cells": len(cells)}


@pytest.fixture
def setup(items, monkeypatch):  # noqa: F811
    product(items, "AE900", "PC-210.Track Group.NEW", "Track Group", "DCF")
    items.commit()
    names = {r["sku"]: r["part_number"] for r in items.execute("SELECT upper(sku) AS sku, part_number FROM products").fetchall()}
    sheet = FakeBomSheet(ROWS, fg=["AE11322"], rm=["AE2511", "AE3590"], names=names)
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
    assert sheet.raw[7] == ["PC-210.Track Group.NEW", "07155-00820", "2"]          # only A, C, F typed
    assert sheet.shown(8)[:6] == ["PC-210.Track Group.NEW", "AE900", "1903523", "AE703", "Nos", "0.5"]
    assert "AE900" in sheet.fg.values() and "AE703" in [x[0] for x in sheet.rm.values()]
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
    assert sheet.raw[2] == [""] * 3 and sheet.raw[3] == [""] * 3               # old rows cleared (A, C, F), not deleted
    assert sheet.shown(7)[:4] == ["D85ESS.TT KIT.ITR", "AE11322", "07155-00820", "AE2511"] and sheet.raw[7][2] == "3"
    kids = {ch["sku"]: ch["qty"] for p in bom.parents(db) if p["sku"] == "AE11322" for ch in p["children"]}
    assert kids == {"AE2511": 3.0, "AE703": 1.0}
    # undo from the Edit history: the old rows back, the new ones empty, the change cancelled, the old BOM back
    rid = db.execute("SELECT apply_request FROM bom_changes WHERE id = %s", (c["id"],)).fetchone()["apply_request"]
    assert sheet_edit.undo(db, str(rid), ADMIN, None, None)["tab"] == "BOM"
    assert sheet.shown(2)[:4] == ["D85ESS.TT KIT.ITR", "AE11322", "07155-00820", "AE2511"] and sheet.raw[7] == [""] * 3
    assert bc.describe(db, c["id"])["status"] == "cancelled"
    kids = {ch["sku"]: ch["qty"] for p in bom.parents(db) if p["sku"] == "AE11322" for ch in p["children"]}
    assert kids == {"AE2511": 2.0, "AE3590": 1.0}


def test_sheet_changed_meanwhile_writes_nothing(setup):
    db, sheet = setup
    c = bc.save(db, {"parent_sku": "AE11322", "lines": [{"sku": "AE2511", "qty": 5}]}, "ramesh")

    def typed(s):           # someone changes the old row's quantity after the platform read the sheet
        s.raw[2][2] = "9"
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
    assert sheet.shown(7)[3] == "AE703"                                        # it was written
    d = bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    assert d["status"] == "in_sheet" and 8 not in sheet.raw                    # not written twice
    rid = db.execute("SELECT apply_request FROM bom_changes WHERE id = %s", (c["id"],)).fetchone()["apply_request"]
    assert db.execute("SELECT count(*) n FROM sheet_edits WHERE request_id = %s", (rid,)).fetchone()["n"] == 6   # A C F + FG + RM B D


def test_same_name_in_the_sheet_is_refused_and_told(setup):
    db, sheet = setup
    product(db, "AE904", "1903523", "Track Bush", "BERCO")     # the same part no. as AE703, first in Raw Material
    db.commit()
    sheet.rm[4] = ["AE904", "Nos"]
    sheet.names["AE904"] = "1903523"
    bom.read_from_sheet(db, sheet, "boss")
    c = bc.save(db, {"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 1}]}, "ramesh")
    assert any("AE904" in x and "wrong SKU" in x for x in c["steps"]["clashes"])
    with pytest.raises(bc.ChangeError, match="AE904"):
        bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    assert 7 not in sheet.raw and bc.describe(db, c["id"])["status"] == "waiting"


def test_lost_answer_but_read_marked_it_done_is_still_logged(setup):
    db, sheet = setup
    c = bc.save(db, {"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 4}]}, "ramesh")
    sheet.lose_answer = 1
    with pytest.raises(bc.ChangeError):
        bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    bom.read_from_sheet(db, sheet, "timer")                                    # the 30-minute read: done
    assert bc.describe(db, c["id"])["status"] == "in_sheet"
    bc.write_to_sheet(db, sheet, c["id"], "ramesh")                            # pressed again: the cells are logged
    assert len(sheet_edit.history(db, tab="BOM")) == 6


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


def test_an_undo_of_a_bom_is_not_undone_again(setup):
    db, sheet = setup
    c = bc.save(db, {"parent_sku": "AE900", "lines": [{"sku": "AE703", "qty": 1}]}, "ramesh")
    bc.write_to_sheet(db, sheet, c["id"], "ramesh")
    rid = db.execute("SELECT apply_request FROM bom_changes WHERE id = %s", (c["id"],)).fetchone()["apply_request"]
    sheet_edit.undo(db, str(rid), ADMIN, None, None)
    undo_rid = db.execute("SELECT request_id FROM sheet_edits WHERE undo_of IS NOT NULL LIMIT 1").fetchone()["request_id"]
    with pytest.raises(sheet_edit.EditError, match="already an Undo"):
        sheet_edit.undo(db, str(undo_rid), ADMIN, None, None)
