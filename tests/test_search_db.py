"""Product search against the PostgreSQL test database."""

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app import api
from app.search import MAX_BULK_LINES, bulk_search, search_products

PRODUCTS = [
    # part_number, norm, sku, description, active
    ("9J5498.CTP", "9J5498CTP", "AE10849", "Spring", True),
    ("9J5498.ITR", "9J5498ITR", "AE10848", "Spring", True),
    ("140-30-16220", "1403016220", "AE3115", "O Ring", True),
    ("06000-06005", "0600006005", "AE1924", "Bearing", True),
    ("OLD-1", "OLD1", "AE9999", "Bearing old", False),
]


@pytest.fixture
def catalog(db):
    with db.cursor() as cur:
        cur.executemany(
            """INSERT INTO products (part_number, part_number_norm, sku, description, unit, extra, row_hash, is_active)
               VALUES (%s, %s, %s, %s, 'Nos', %s, 'x', %s)""",
            [(pn, n, sku, d, Jsonb({"MAKE": "CTP"}), a) for pn, n, sku, d, a in PRODUCTS],
        )
    db.commit()
    return db


def top(result):
    return result["results"][0]["part_number"]


def test_found_by_replacement_number(catalog):
    """THR-03082: the customer writes the OEM number (47636548); our list has it in REPL. NO."""
    with catalog.cursor() as cur:
        cur.execute("""INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash)
                       VALUES ('M18X65 MM', 'M18X65MM', 'AE11538', 'Hex Bolt', %s, 'x')""",
                    (Jsonb({"REPL. NO.": "01010-81865 / 14X-30-78671/01B0730/47636548"}),))
    catalog.commit()
    r = bulk_search(catalog, [{"query": "47636548"}, {"query": "14X3078671"}, {"query": "4763654"},
                              {"query": "4763"}])
    assert [(x["status"], x["results"][0]["sku"] if x["results"] else None) for x in r] == [
        ("found", "AE11538"), ("found", "AE11538"),
        ("did_you_mean", "AE11538"),   # one digit missing: suggested, never picked by itself
        ("not_found", None)]           # a short piece of a number is not a match
    assert r[0]["results"][0]["matched_by"] == "replacement number"
    assert r[0]["results"][0]["repl_match"] == "47636548"
    assert r[2]["results"][0]["matched_by"] == "replacement number (close)"


def test_close_replacement_number(catalog):
    """A typo in an OEM number (B instead of 8) still finds the product through REPL. NO."""
    catalog.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                    "VALUES ('Case1650.Segment', 'CASE1650SEGMENT', 'AE11248', 'Segment', %s, 'x')",
                    (Jsonb({"REPL. NO.": "47680438"}),))
    catalog.commit()
    r = search_products(catalog, "4768043B")
    assert not r["exact"] and top(r) == "Case1650.Segment"
    assert r["results"][0]["repl_match"] == "47680438" and r["results"][0]["score"] < 1
    assert bulk_search(catalog, [{"query": "4768043B"}])[0]["status"] == "did_you_mean"
    assert bulk_search(catalog, [{"query": "99999999"}])[0]["status"] == "not_found"


def test_replacement_number_with_slash_inside(catalog):
    """JCB numbers have a slash inside: REPL. NO. '335/C2564' must be found by '335/C2564' (Megha PO)."""
    catalog.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                    "VALUES ('JS-145.Upper Roller.Imp', 'JS145UPPERROLLERIMP', 'AE9803', 'Upper Roller', %s, 'x'), "
                    "('M16X55 MM.UNB', 'M16X55MMUNB', 'AE11515', 'Bolt', %s, 'x')",
                    (Jsonb({"REPL. NO.": "335/C2564"}),
                     Jsonb({"REPL. NO.": "01050-31655/1316/3713D/1316/3713Z / 332/C2439+332/C2440"})))
    catalog.commit()
    r = bulk_search(catalog, [{"query": "335/C2564"}, {"query": "1316/3713Z"}, {"query": "332/C2440"}])
    assert [(x["status"], x["results"][0]["sku"]) for x in r] == [
        ("found", "AE9803"), ("found", "AE11515"), ("found", "AE11515")]
    assert r[0]["results"][0]["repl_match"] == "335/C2564"


def test_replacement_match_shown_next_to_own_part_number(catalog):
    """47636548 is product A's own part number AND in product B's REPL. NO.: both are found, A first."""
    catalog.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) "
                    "VALUES ('47636548', '47636548', 'AE1', 'Bolt OEM', '{}', 'x'), "
                    "('M18X65 MM', 'M18X65MM', 'AE11538', 'Hex Bolt', %s, 'x')",
                    (Jsonb({"REPL. NO.": "01010-81865 / 47636548"}),))
    catalog.commit()
    r = search_products(catalog, "47636548")
    assert r["exact"] and [x["sku"] for x in r["results"][:2]] == ["AE1", "AE11538"]
    line = bulk_search(catalog, [{"query": "47636548"}])[0]
    assert line["status"] == "found" and [x["sku"] for x in line["results"]] == ["AE1", "AE11538"]


def test_exact_part_number_with_different_separators(catalog):
    r = search_products(catalog, "140 30 16220")
    assert r["exact"] and top(r) == "140-30-16220"


def test_exact_match_hides_results_below_80_percent(catalog):
    r = search_products(catalog, "9J5498.CTP")
    assert r["exact"] and top(r) == "9J5498.CTP"
    assert all(x["score"] >= 0.80 for x in r["results"])


def test_no_exact_match_keeps_did_you_mean_below_80_percent(catalog):
    r = search_products(catalog, "9J5A98")  # scores ~0.79, must still be suggested
    assert not r["exact"] and r["count"] >= 1


def test_exact_sku(catalog):
    r = search_products(catalog, "ae3115")
    assert r["exact"] and top(r) == "140-30-16220"


def test_prefix_finds_all_makes(catalog):
    r = search_products(catalog, "9J5498")
    assert not r["exact"] and r["did_you_mean"]
    assert {x["part_number"] for x in r["results"][:2]} == {"9J5498.CTP", "9J5498.ITR"}


def test_typo_in_part_number(catalog):
    assert top(search_products(catalog, "9J5A98")).startswith("9J5498")


def test_typo_in_description(catalog):
    r = search_products(catalog, "bearnig")
    assert r["did_you_mean"] and top(r) == "06000-06005"


def test_description_word_is_not_called_exact(catalog):
    r = search_products(catalog, "spring")
    assert not r["exact"] and r["count"] == 2


def test_inactive_products_hidden(catalog):
    r = search_products(catalog, "OLD-1")
    assert all(x["part_number"] != "OLD-1" for x in r["results"])


def test_results_include_extra_columns(catalog):
    assert search_products(catalog, "AE3115")["results"][0]["extra"]["MAKE"] == "CTP"


def test_empty_query_rejected(catalog):
    with pytest.raises(ValueError):
        search_products(catalog, "   ")


def test_bulk_search_statuses_and_order(catalog):
    lines = [{"query": "140-30-16220", "qty": "2"}, {"query": ""}, {"query": "ae1924"},
             {"query": "9J5A98"}, {"query": "ZZZZ-0000"}]
    out = bulk_search(catalog, lines)
    assert [x["line"] for x in out] == [1, 2, 3, 4, 5]
    assert [x["status"] for x in out] == ["found", "empty", "found", "did_you_mean", "not_found"]
    assert out[0]["qty"] == "2" and out[0]["results"][0]["sku"] == "AE3115"
    assert len(out[0]["results"]) == 1  # found -> only the exact product, no look-alikes
    assert out[2]["results"][0]["part_number"] == "06000-06005"
    assert 1 <= len(out[3]["results"]) <= 3
    assert out[4]["results"] == []


def test_voe_prefix_is_optional_for_exact(catalog):
    catalog.execute("INSERT INTO products (part_number, part_number_norm, sku, description, row_hash) "
                    "VALUES ('24585907', '24585907', 'AE12226', 'V Belt Pulley', 'x'), "
                    "('VOE17418268', 'VOE17418268', 'AE5000', 'V Belt', 'x')")
    catalog.commit()
    assert search_products(catalog, "VOE24585907")["exact"]
    assert search_products(catalog, "17418268")["exact"]


def test_bulk_does_not_suggest_different_numbers(catalog):
    catalog.execute("INSERT INTO products (part_number, part_number_norm, sku, description, row_hash) "
                    "VALUES ('14729840', '14729840', 'AE11760', 'Seal', 'x'), ('1473309.ITR', '1473309ITR', 'AE12029', 'Link', 'x')")
    catalog.commit()
    out = bulk_search(catalog, [{"query": "VOE14723460"}, {"query": "14733931"}, {"query": "14729841"}])
    assert [x["status"] for x in out] == ["not_found", "not_found", "did_you_mean"]  # last: one wrong digit


def test_bulk_search_line_limit(catalog):
    with pytest.raises(ValueError, match="at most"):
        bulk_search(catalog, [{"query": "x"}] * (MAX_BULK_LINES + 1))


def test_search_endpoint_and_page(catalog, test_db_url, monkeypatch):
    monkeypatch.setattr(api, "connect", lambda: psycopg.connect(test_db_url, row_factory=dict_row))
    client = TestClient(api.app)
    assert client.get("/products/search", params={"q": "9J5498"}).json()["did_you_mean"] is True
    assert client.get("/products/search", params={"q": " "}).status_code == 422
    bulk = client.post("/products/search/bulk", json={"lines": [{"query": "AE3115"}, {"query": "nothing-here-999"}]}).json()
    assert bulk["summary"] == {"found": 1, "did_you_mean": 0, "not_found": 1}
    page = client.get("/")
    assert page.status_code == 200 and "Product Search" in page.text
