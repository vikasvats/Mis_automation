"""The ONE live picklist link of every warehouse (2026-12-12): all orders as sheets, customer part no., stock, short items."""
import json

from app import auth
from app import picklist_link as pl
from tests.test_picklist_link import add, client, item, path, wid  # noqa: F401  (client: the fixture)
from tests.test_warehouse import login


def share(db):
    return pl.share_path(db)


def test_one_link_shows_every_warehouse_without_login(db, client):
    add(db, "AEE/ORD/1", [item("AE1", 4, "122"), item("AE2", 2, "BH-3")])
    r = client.get(share(db) + "/data")
    assert r.status_code == 200
    d = r.json()
    assert d["all"] and d["name"] == "All orders" and {w["name"] for w in d["warehouses"]} == {"Office", "Godown Bhalaswa"}
    assert {(x["sku"], x["wid"]) for x in d["rows"]} == {("AE1", wid(db, "office")), ("AE2", wid(db, "godown"))}
    assert "777" not in json.dumps(d) and "price" not in json.dumps(d)
    assert client.get(share(db), follow_redirects=False).status_code == 200            # the page itself
    one = client.get(path(db, "godown") + "/data").json()                               # a warehouse's own link still works
    assert not one["all"] and [x["sku"] for x in one["rows"]] == ["AE2"] and len(one["warehouses"]) == 1


def test_a_new_link_stops_the_old_one(db, client):
    old = share(db)
    pl.new_share(db, "boss")
    assert share(db) != old
    assert client.get(old + "/data").status_code == 404 and client.get(share(db) + "/data").status_code == 200


def test_only_an_admin_makes_a_new_link(db, client, monkeypatch):
    monkeypatch.setenv("REQUIRE_2FA", "none")
    _, pw = auth.create_user(db, "kavita", "", "staff", "test")
    login(db, client, "kavita", pw)
    assert client.post("/admin/picklist-share/new-link").status_code == 403
    client.post("/auth/logout")
    _, pw = auth.create_user(db, "boss", "", "admin", "test")
    login(db, client, "boss", pw)
    old = share(db)
    r = client.post("/admin/picklist-share/new-link")
    assert r.status_code == 200 and r.json()["all"] == share(db) != old
    assert client.get("/picklist/links").json()["all"] == share(db)


def test_customer_part_no_stock_and_short(db):
    db.execute("INSERT INTO product_stock (sku, closing_stock) VALUES ('AE1', 3), ('AE2', 0), ('AE3', 9)")
    db.execute("INSERT INTO quote_client_parts (party_key, sku, client_part) VALUES ('CLIENTB', 'AE1', 'Q-111'), ('CLIENTB', 'AE2', 'Q-222')")
    db.execute("""INSERT INTO price_list (party_key, party, sku, client_part, rate, source, updated_by)
                  VALUES ('CLIENTB', 'CLIENT <b>', 'AE2', 'PL-222', 10, 'test', 'test')""")
    db.commit()
    # saved with the stock of that moment: AE1 had 8 (enough), AE2 had 1 for 2 (short), AE3 has none saved (stock of now)
    add(db, "AEE/ORD/1", [item("AE1", 4, "122", stock="8", over=False), item("AE2", 2, "122", stock="1", over=True), item("AE3", 12, "122")])
    r = {x["sku"]: x for x in pl.rows(db, None)}
    assert (r["AE1"]["cust"], r["AE2"]["cust"], r["AE3"]["cust"]) == ("Q-111", "PL-222", "")       # the price list wins
    assert (r["AE1"]["stock"], r["AE1"]["short"]) == (8, False)
    assert (r["AE2"]["stock"], r["AE2"]["short"]) == (1, True)
    assert (r["AE3"]["stock"], r["AE3"]["short"]) == (9, True)
    assert r["AE1"]["date"] == r["AE1"]["day"]


def test_login_comes_back_to_the_link():
    page = open("app/static/login.html", encoding="utf-8").read()
    assert "live-picklist\\/[a-f0-9]{32}|warehouse" in page and "location.replace(home)" in page
