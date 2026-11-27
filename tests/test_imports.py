"""Import Stock Entry: saved here first, then appended to IMPORT IN (+ location tab) via the form's script."""
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg.types.json import Json

from app import imports
from app.import_sheet import ImportSheet, ImportSheetError, ImportSheetNotConfigured, get_import_sheet
from app.imports import ImportError_

TODAY = date.today()
OPTS = {"parties": ["KUNSHAN KENSETSU BUHIN CO. LTD", "USCO SPA"], "currencies": ["USD", "EUR"], "features": ["weight"]}


class FakeForm:
    """Behaves like ImportApi.gs: remembers request ids, checks duplicate invoices, makes the location tab."""

    def __init__(self):
        self.rows = []            # IMPORT IN rows: (party, invoice_no, sku)
        self.seen = {}
        self.calls = 0
        self.down = False
        self.lose_answer = False
        self.tab_fails = False
        self.tabs = []
        self.last = None

    def options(self):
        if self.down:
            raise ImportSheetError("Could not reach the Import form: timeout")
        return dict(OPTS)

    def save(self, request_id, entry, confirm):
        self.calls += 1
        self.last = entry
        if self.down:
            raise ImportSheetError("Could not reach the Import form: timeout")
        if request_id in self.seen:
            result = self.seen[request_id]
            if result["location"]["status"] != "ok" and not self.tab_fails:
                result["location"] = self._tab(entry)
            return result
        if not confirm:
            found = [i for i, r in enumerate(self.rows) if r[:2] == (entry["party"], entry["invoice_no"])]
            if found:
                return {"status": "duplicate_invoice", "rows": len(found), "first_row": found[0] + 3}
        first = len(self.rows) + 3
        self.rows += [(entry["party"], entry["invoice_no"], it["sku"]) for it in entry["items"]]
        result = {"status": "ok", "first_row": first, "rows": len(entry["items"]),
                  "location": {"status": "error", "message": "Location sheet not created: quota"} if self.tab_fails
                  else self._tab(entry)}
        self.seen[request_id] = result
        if self.lose_answer:
            self.lose_answer = False
            raise ImportSheetError("Could not reach the Import form: read timed out")
        return result

    def _tab(self, entry):
        name = entry["invoice_no"] if entry["invoice_no"] not in self.tabs else entry["invoice_no"] + "_1"
        self.tabs.append(name)
        return {"status": "ok", "tab": name}


@pytest.fixture
def products(db):
    def add(part, sku, desc, extra):
        return db.execute(
            """INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash)
               VALUES (%s, %s, %s, %s, %s, 'x') RETURNING id""",
            (part, part.upper().replace(".", "").replace("-", ""), sku, desc, Json(extra))).fetchone()["id"]
    ids = {"roller": add("20Y-30-00014.KTSU", "AE4582", "PC-210.Track Roller",
                         {"MAKE": "KTSU", "LOCATION": "BH/13", "REPL. NO.": "20Y-30-00012"}),
           "upper": add("8E5600.KTSU", "AE9960", "Upper Roller", {"MAKE": "KTSU", "LOCATION": "BH"}),
           "nosku": add("NO.SKU", None, "Thing", {})}
    db.commit()
    return ids


def entry(products, **over):
    data = {"request_id": uuid.uuid4(), "party": "kunshan kensetsu buhin co. ltd", "invoice_no": "TS260910-1",
            "invoice_date": TODAY - timedelta(days=30), "eway_bill": "7316 9011 9427",
            "lines": [{"product_id": products["roller"], "received_date": TODAY, "quantity": Decimal("168"),
                       "unit_price": Decimal("65"), "currency": "usd"},
                      {"product_id": products["upper"], "received_date": TODAY, "quantity": Decimal("40"),
                       "unit_price": Decimal("39.125"), "currency": "USD"}]}
    data.update(over)
    return data


def test_save_sends_same_columns_and_makes_location_tab(db, products):
    form = FakeForm()
    e = imports.create_and_send(db, form, entry(products), OPTS)
    assert e["status"] == "sent" and e["sheet_first_row"] == 3 and e["location_tab"] == "TS260910-1"
    assert e["party"] == "KUNSHAN KENSETSU BUHIN CO. LTD"          # exactly as in the form's list
    sent = form.last
    assert (sent["invoice_no"], sent["eway_bill"], sent["invoice_date"]) == \
        ("TS260910-1", "7316 9011 9427", (TODAY - timedelta(days=30)).isoformat())
    assert sent["items"][0] == {"sku": "AE4582", "date": TODAY.isoformat(), "quantity": 168, "unit_price": 65,
                                "currency": "USD", "weight": None, "part_no": "20Y-30-00014.KTSU", "repl_no": "20Y-30-00012",
                                "description": "PC-210.Track Roller", "make": "KTSU", "location": "BH/13"}
    assert sent["items"][1]["unit_price"] == 39.125
    assert e["totals"] == {"USD": "12485.00"}                        # 168*65 + 40*39.125
    json.dumps(sent)


SEEDS = ["LUOYANG GUANZHUO", "DAECHANG FORGING", "MTW", "KUNSHAN KENSETSU", "JIAXING JMAN MECHANICAL DESIGN CO LTD",
         "NINGBO FENGHUA ND MACHINERY CO LTD", "CQC SUPPLY CHAIN MANAGEMENT"]


def seed_weight_list(db):
    with db.cursor() as cur:
        cur.executemany("INSERT INTO party_settings (party, record_weight, is_prefix) VALUES (%s, true, true)", [(s,) for s in SEEDS])
    db.commit()


def test_record_weight_starts_ticked_for_listed_parties(db):
    seed_weight_list(db)
    parties = ["KUNSHAN KENSETSU BUHIN CO. LTD", "MTW WEAR PARTS (SUZHOU) CO LTD", "DAECHANG FORGING", "USCO SPA",
               "MTK", "KB PARTS"]
    assert imports.weight_defaults(db, parties) == {
        "KUNSHAN KENSETSU BUHIN CO. LTD": True, "MTW WEAR PARTS (SUZHOU) CO LTD": True, "DAECHANG FORGING": True,
        "USCO SPA": False, "MTK": False, "KB PARTS": False}


def test_weight_is_optional_per_row_and_sent_when_known(db, products):
    """Record weight ticked: known weights are saved; a blank (or 0) weight is saved as "no weight" (column S empty)."""
    data = entry(products, record_weight=True)
    data["lines"][0]["weight"] = Decimal("21.5")                 # row 2 has no weight: still saved
    form = FakeForm()
    e = imports.create_and_send(db, form, data, OPTS)
    assert e["status"] == "sent" and e["record_weight"] is True
    assert [it["weight"] for it in form.last["items"]] == [21.5, None]
    assert [ln["weight"] for ln in e["lines"]] == [Decimal("21.5"), None]
    # 0 means "not known" too; text is still refused
    zero = entry(products, record_weight=True, invoice_no="Z-1")
    zero["lines"][0]["weight"], zero["lines"][1]["weight"] = Decimal("0"), Decimal("818")
    form2 = FakeForm()
    imports.create_and_send(db, form2, zero, OPTS)
    assert [it["weight"] for it in form2.last["items"]] == [None, 818]
    bad = entry(products, record_weight=True, invoice_no="B-1")
    bad["lines"][0]["weight"] = "abc"
    with pytest.raises(ImportError_) as exc:
        imports.create_and_send(db, FakeForm(), bad, OPTS)
    assert any("Weight must be a number" in p for p in exc.value.problems)


def test_old_script_without_weight_support_is_refused(db, products):
    data = entry(products, record_weight=True)
    for ln in data["lines"]:
        ln["weight"] = Decimal("1")
    old = {**OPTS, "features": []}
    with pytest.raises(ImportError_, match="publish the new version of ImportApi.gs"):
        imports.create_and_send(db, FakeForm(), data, old)
    imports.create_and_send(db, FakeForm(), entry(products), old)   # without weight it still works


def test_weights_are_ignored_when_not_ticked(db, products):
    data = entry(products)
    data["lines"][0]["weight"] = Decimal("5")                     # typed, then the box was unticked
    form = FakeForm()
    imports.create_and_send(db, form, data, OPTS)
    assert [it["weight"] for it in form.last["items"]] == [None, None]


def test_party_choice_is_remembered_only_when_saved(db, products):
    seed_weight_list(db)
    party = "KUNSHAN KENSETSU BUHIN CO. LTD"
    # a listed party saved WITHOUT weight: next time it starts unticked
    imports.create_and_send(db, FakeForm(), entry(products, record_weight=False), OPTS)
    assert imports.weight_defaults(db, [party]) == {party: False}
    # USCO ticked and saved: next time it starts ticked
    data = entry(products, party="USCO SPA", invoice_no="000-9345/2026", record_weight=True)
    for ln in data["lines"]:
        ln["weight"] = Decimal("14.5")
    imports.create_and_send(db, FakeForm(), data, OPTS)
    assert imports.weight_defaults(db, ["USCO SPA"]) == {"USCO SPA": True}
    # a failed save (Google down) remembers nothing
    form = FakeForm()
    form.down = True
    imports.create_and_send(db, form, entry(products, invoice_no="X-1", record_weight=True,
                                            lines=[{**data["lines"][0], "product_id": products["roller"]}]), OPTS)
    assert imports.weight_defaults(db, [party]) == {party: False}


def test_double_click_is_one_entry(db, products):
    form, data = FakeForm(), entry(products)
    a = imports.create_and_send(db, form, data, OPTS)
    b = imports.create_and_send(db, form, data, OPTS)
    assert a["id"] == b["id"] and form.calls == 1 and len(form.rows) == 2


def test_google_down_then_retry(db, products):
    form = FakeForm()
    form.down = True
    e = imports.create_and_send(db, form, entry(products), OPTS)
    assert e["status"] == "failed" and form.rows == []
    form.down = False
    e = imports.send(db, form, e["id"])
    assert e["status"] == "sent" and len(form.rows) == 2


def test_lost_answer_retry_never_adds_twice(db, products):
    form = FakeForm()
    form.lose_answer = True
    e = imports.create_and_send(db, form, entry(products), OPTS)
    assert e["status"] == "failed"
    e = imports.send(db, form, e["id"])
    assert e["status"] == "sent" and len(form.rows) == 2 and form.tabs == ["TS260910-1"]


def test_duplicate_invoice_asks_then_save_anyway_or_cancel(db, products):
    form = FakeForm()
    imports.create_and_send(db, form, entry(products), OPTS)
    again = imports.create_and_send(db, form, entry(products), OPTS)
    assert again["status"] == "failed" and again["duplicate_invoice"] and "already in IMPORT IN" in again["error"]
    assert len(form.rows) == 2                                         # nothing written
    third = imports.create_and_send(db, form, entry(products), OPTS)
    assert imports.cancel(db, third["id"])["status"] == "cancelled"
    anyway = imports.send(db, form, again["id"], confirm_duplicate=True)
    assert anyway["status"] == "sent" and len(form.rows) == 4 and anyway["location_tab"] == "TS260910-1_1"


def test_location_tab_failure_keeps_rows_and_retries_only_the_tab(db, products):
    form = FakeForm()
    form.tab_fails = True
    e = imports.create_and_send(db, form, entry(products), OPTS)
    assert e["status"] == "sent" and e["location_tab"] is None and "quota" in e["location_error"]
    form.tab_fails = False
    e = imports.send(db, form, e["id"])
    assert e["status"] == "sent" and e["location_tab"] == "TS260910-1" and e["location_error"] is None
    assert len(form.rows) == 2                                         # IMPORT IN not written again
    assert imports.send(db, form, e["id"])["location_tab"] == "TS260910-1" and form.calls == 2  # done: no call


def test_every_problem_listed_nothing_saved(db, products):
    bad = entry(products, party="Someone Else", invoice_no=" ", eway_bill="", invoice_date=TODAY + timedelta(days=1),
                lines=[{"product_id": products["nosku"], "received_date": TODAY, "quantity": 1, "unit_price": 1,
                        "currency": "USD"},
                       {"product_id": products["roller"], "received_date": TODAY + timedelta(days=2), "quantity": 0,
                        "unit_price": -1, "currency": "INR"},
                       {"product_id": 999999, "received_date": TODAY, "quantity": 1, "unit_price": 1, "currency": "USD"}])
    with pytest.raises(ImportError_) as exc:
        imports.create_and_send(db, FakeForm(), bad, OPTS)
    p = " ".join(exc.value.problems)
    for words in ("not in the Party list", "Invoice No. is required", "E-Way Bill", "Invoice Date can't be in the future",
                  "has no SKU", "Date can't be in the future", "Quantity must be more than 0", "can't be negative",
                  "Currency INR is not in the form's list", "Item 3: pick a product"):
        assert words in p, words
    assert db.execute("SELECT count(*) AS n FROM import_entries").fetchone()["n"] == 0


def test_received_date_before_invoice_date_is_refused(db, products):
    data = entry(products)
    data["lines"][0]["received_date"] = data["invoice_date"] - timedelta(days=1)
    with pytest.raises(ImportError_, match="before the Invoice Date"):
        imports.create_and_send(db, FakeForm(), data, OPTS)


def test_currencies_are_the_fixed_list_not_the_sheet(monkeypatch):
    imports.clear_options_cache()
    assert imports.options(FakeForm())["currencies"] == ["USD", "SGD", "RMB", "EUR"]   # the form says USD, EUR
    from app import config
    monkeypatch.setenv("IMPORT_CURRENCIES", "usd, aed")
    assert config.Settings().import_currencies == ("USD", "AED")
    imports.clear_options_cache()


def test_options_cache_and_fallback():
    imports.clear_options_cache()
    form = FakeForm()
    assert imports.options(form)["parties"] == OPTS["parties"]
    form.down = True
    assert imports.options(form, refresh=True)["stale"] is True
    imports.clear_options_cache()
    with pytest.raises(ImportSheetError):
        imports.options(form)
    imports.clear_options_cache()


def test_recent_hides_test_entries(db, products):
    form = FakeForm()
    a = imports.create_and_send(db, form, entry(products), OPTS)
    b = imports.create_and_send(db, form, entry(products, invoice_no="HM20261111001"), OPTS)
    db.execute("UPDATE import_entries SET is_test = true WHERE id = %s", (a["id"],))
    db.commit()
    rows = imports.recent(db)
    assert [r["id"] for r in rows] == [b["id"]] and rows[0]["currencies"] == "USD"


def test_not_connected_is_explained(monkeypatch):
    from app import config
    monkeypatch.setattr(config, "get_settings", lambda: type("S", (), {"import_script_url": None, "import_script_token": None})())
    import app.import_sheet as m
    monkeypatch.setattr(m, "get_settings", config.get_settings)
    with pytest.raises(ImportSheetNotConfigured, match="IMPORT_SCRIPT_URL"):
        get_import_sheet()


def test_save_through_the_api(monkeypatch, test_db_url, db, products):
    from app import api
    form = FakeForm()
    imports.clear_options_cache()
    monkeypatch.setattr(api, "get_import_sheet", lambda: form)
    monkeypatch.setattr(api, "connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    client = TestClient(api.app)
    assert client.get("/imports/options").json()["currencies"] == ["USD", "SGD", "RMB", "EUR"]  # fixed list
    body = json.loads(json.dumps(entry(products), default=str))
    r = client.post("/imports", json=body)
    assert r.status_code == 200, r.text
    eid = r.json()["id"]
    assert r.json()["status"] == "sent" and client.get("/imports").json()["entries"][0]["id"] == eid
    assert client.get(f"/imports/{eid}").json()["lines"][0]["sku"] == "AE4582"
    bad = client.post("/imports", json={**body, "request_id": str(uuid.uuid4()), "party": "Nobody"})
    assert bad.status_code == 422 and "Party" in bad.json()["detail"]["problems"][0]
    imports.clear_options_cache()


def test_import_sheet_reads_answers(monkeypatch):
    import app.import_sheet as m

    class Resp:
        def __init__(self, status, data):
            self.status_code, self._data = status, data

        def json(self):
            if isinstance(self._data, Exception):
                raise self._data
            return self._data

    monkeypatch.setattr(m.requests, "get", lambda *a, **k: Resp(200, {"status": "ok", "parties": ["A"], "currencies": ["usd"]}))
    assert ImportSheet("u").options() == {"parties": ["A"], "currencies": ["USD"], "features": []}  # old script
    monkeypatch.setattr(m.requests, "post", lambda *a, **k: Resp(200, {"status": "error", "message": "Party \"X\" is not"}))
    with pytest.raises(ImportSheetError, match="Party"):
        ImportSheet("u").save("id", {}, False)
    monkeypatch.setattr(m.requests, "post", lambda *a, **k: Resp(200, ValueError("html")))
    with pytest.raises(ImportSheetError, match="Who has access: Anyone"):
        ImportSheet("u").save("id", {}, False)
