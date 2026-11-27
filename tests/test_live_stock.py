"""Stock of NOW for rows a page searched earlier (Multiple search, Upload document, Punch Order).

The bug: a document was read while AE12151 had stock 0; later the list under "type SKU / part no." showed
"AE12151 ... stock 7", but choosing it kept the row's old copy (0, "short 2"). The page now asks /products/stock
for the current figures every time the IMS tab is read again, and uses the chosen copy.
"""

from contextlib import contextmanager

from fastapi.testclient import TestClient

from app import api


def _client(db, monkeypatch):
    @contextmanager
    def conn():
        yield db

    monkeypatch.setattr(api, "connect", conn)
    return TestClient(api.app)


def test_products_stock_now(db, monkeypatch):
    db.execute("INSERT INTO product_stock (sku, closing_stock) VALUES "
               "('AE12151', 7), ('AE7739', 0), ('AE5', 2.5), ('AE6', NULL)")
    db.commit()
    c = _client(db, monkeypatch)
    r = c.post("/products/stock", json={"skus": ["ae12151", " AE7739 ", "AE5", "AE6", "AE404", "", "AE12151"]})
    assert r.status_code == 200
    # upper case, each SKU once; not in the IMS tab / blank there -> null (the page shows "—")
    assert r.json() == {"stock": {"AE12151": 7, "AE404": None, "AE5": 2.5, "AE6": None, "AE7739": 0}}


def test_products_stock_follows_the_ims_tab(db, monkeypatch):
    db.execute("INSERT INTO product_stock (sku, closing_stock) VALUES ('AE12151', 0)")
    db.commit()
    c = _client(db, monkeypatch)
    assert c.post("/products/stock", json={"skus": ["AE12151"]}).json()["stock"]["AE12151"] == 0
    db.execute("UPDATE product_stock SET closing_stock = 7 WHERE sku = 'AE12151'")   # the IMS tab read again
    db.commit()
    assert c.post("/products/stock", json={"skus": ["AE12151"]}).json()["stock"]["AE12151"] == 7


def test_products_stock_limits(db, monkeypatch):
    c = _client(db, monkeypatch)
    assert c.post("/products/stock", json={"skus": []}).json() == {"stock": {}}
    assert c.post("/products/stock", json={}).json() == {"stock": {}}
    assert c.post("/products/stock", json={"skus": [f"AE{i}" for i in range(5001)]}).status_code == 422
