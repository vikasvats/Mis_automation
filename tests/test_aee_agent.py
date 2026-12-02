"""AEE Agent in Multiple search: the part no. inside a pasted line, memory per client first, prefix / suffix rules that
are used only after an admin approves them (the user's choices 2026-12-02; no AI)."""
import uuid
from datetime import date

import pytest
from psycopg.types.json import Jsonb

from app import aee_agent as aee
from app import quotation as qt
from app.utils import normalize_part_number


def add(db, part, sku, repl=""):
    db.execute("INSERT INTO products (part_number, part_number_norm, sku, description, extra, row_hash) VALUES (%s, %s, %s, 'x', %s, 'x')",
               (part, normalize_part_number(part), sku, Jsonb({"REPL. NO.": repl} if repl else {})))


@pytest.fixture
def items(db):
    add(db, "14530989", "AE1449")
    add(db, "YN12B02403P1", "AE12189")
    add(db, "9J5498.CTP", "AE600")
    add(db, "SK-220.Master Link", "AE5000")
    add(db, "22B-70-11111", "AE7000")
    add(db, "707-98-46280", "AE7100")
    db.commit()
    return db


def ex(db, *lines, party="MEGHA"):
    return aee.extract(db, party, list(lines))


def test_the_part_no_in_the_line(items):
    a, b, c, d = ex(items, "Bushing YN12B02403P1 SK220", "Track roller SK220", "SK220", "Hex bolt M20X70")
    assert (a["part"], a["via"]) == ("YN12B02403P1", "list")              # not the machine model SK220
    assert b == {} and c["part"] == "SK220" and d == {}                      # a model only when the line has nothing else
    n = ex(items, "Strainer KM-14530989-A")[0]
    assert (n["part"], n["query"], n["via"], n["prefix"], n["suffix"]) == ("KM-14530989-A", "14530989", "near", "KM", "A")


def test_memory_this_client_first(items):
    aee.learn(items, "Megha Engineering", [{"alias": "CLI-XYZ-77", "sku": "AE1449"}], "ram")
    got = ex(items, "Seal CLI-XYZ-77", party="MEGHA ENGINEERING")[0]
    assert (got["via"], got["sku"], got["this_client"]) == ("memory", "AE1449", True)
    assert ex(items, "CLIXYZ77", party="Other Ltd")[0]["sku"] == "AE1449"          # another client: only one SKU ever
    aee.learn(items, "Third Ltd", [{"alias": "CLI-XYZ-77", "sku": "AE600"}], "ram")
    assert ex(items, "CLI-XYZ-77", party="Other Ltd")[0] == {}                       # two SKUs: not guessed
    assert ex(items, "CLI-XYZ-77", party="Megha Engineering")[0]["sku"] == "AE1449"  # this client's own
    # a description without any part no. is remembered too
    aee.learn(items, "Megha Engineering", [{"alias": "Track roller SK220 big", "sku": "AE7100"}], "ram")
    assert ex(items, "Track  roller SK220 big", party="Megha Engineering")[0]["sku"] == "AE7100"


def test_rules_need_three_examples_and_an_approval(items):
    r = aee.learn(items, "A", [{"alias": "14530989", "sku": "AE1449"}, {"alias": "9J5498", "sku": "AE600"}])
    assert r == {"remembered": 0, "examples": 0}                               # written as in our list: nothing to learn
    aee.learn(items, "A", [{"alias": "KM-14530989", "sku": "AE1449"}, {"alias": "KM 9J5498", "sku": "AE600"}])
    aee.learn(items, "A", [{"alias": "KM-14530989", "sku": "AE1449"}])          # the same again: counted once
    lr = aee.learning(items)
    assert [(x["value"], x["examples"]) for x in lr["learning"]] == [("KM", 2)] and aee.waiting_count(items) == 0
    rid = lr["learning"][0]["id"]
    with pytest.raises(aee.AeeError, match="after 3"):
        aee.decide(items, rid, True, "boss")
    aee.learn(items, "B", [{"alias": "KM YN12B02403P1", "sku": "AE12189"}])
    assert aee.waiting_count(items) == 1
    # not approved yet: only offered ("near")
    assert ex(items, "Pin KM-22B-70-11111", party="Z")[0]["via"] == "near"
    aee.decide(items, rid, True, "boss")
    got = ex(items, "Pin KM-22B-70-11111", party="Z")[0]
    assert (got["via"], got["query"], got["prefix"]) == ("rule", "22B-70-11111", "KM")
    assert aee.learning(items)["approved"][0]["decided_by"] == "boss"
    aee.decide(items, rid, False, "boss")                                       # stop using it
    assert ex(items, "Pin KM-22B-70-11111", party="Z")[0]["via"] == "near"


def test_forget_and_quotation_save_teaches(items):
    aee.learn(items, "A Ltd", [{"alias": "ZZ-707-98-46280", "sku": "AE7100"}], "ram")
    a = aee.learning(items)["aliases"][0]
    assert (a["party"], a["alias"], a["sku"]) == ("A Ltd", "ZZ-707-98-46280", "AE7100")
    aee.forget(items, a["party_key"], a["alias_norm"], a["sku"])
    with pytest.raises(aee.AeeError):
        aee.forget(items, a["party_key"], a["alias_norm"], a["sku"])
    b = {"request_id": str(uuid.uuid4()), "party": "B Ltd", "quote_date": date.today().isoformat(),
         "lines": [{"sku": "AE7000", "qty": 1, "rate": 5, "client_part": "QQ-22B-70-11111"}]}
    qt.save(items, b, {"username": "ram", "role": "staff"})
    rules = aee.learning(items)["learning"]
    assert ("prefix", "QQ", 1) in [(x["kind"], x["value"], x["examples"]) for x in rules]


def test_general_words_and_another_clients_make(items):
    add(items, "80X95X60", "AE4557")
    for pk, sku, cp in (("MONTECARLO", "AE12189", "YN12B02403P1"), ("XLTD", "AE7100", "M20X70")):
        items.execute("INSERT INTO quote_client_parts (party_key, sku, client_part) VALUES (%s, %s, %s)", (pk, sku, cp))
    items.commit()
    # our own part no.: another client's make is not used (the search shows the makes); this client's is
    assert ex(items, "YN12B02403P1", party="Other")[0]["via"] == "list"
    assert ex(items, "YN12B02403P1", party="Montecarlo")[0]["via"] == "memory"
    # a size alone in a longer line is too general to remember; the whole line is fine
    assert ex(items, "Hex bolt M20X70", party="XLTD")[0] == {}
    assert ex(items, "M20X70", party="XLTD")[0]["sku"] == "AE7100"
    # a size of our list loses to the client's own number in the same line
    assert ex(items, "Bush 80X95X60 YN99Z99999P1")[0] == {}
    assert ex(items, "Bush 80X95X60")[0]["part"] == "80X95X60"
