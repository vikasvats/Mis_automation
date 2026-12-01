"""Quotation (sample): rate suggestions per SKU from Order_Log (this client / others), the last purchase cost and stock."""
from app import quotation
from tests.test_dashboard import data  # noqa: F401  (the fixture: MANUAL + IMPORT + ORDERS)


def test_suggest_rates(data):
    from app import dashboard as d
    lines = data.execute("SELECT customer, upper(sku) AS sku, unit_price FROM order_log_lines WHERE unit_price > 0 ORDER BY order_date DESC").fetchall()
    assert lines, "the sample Order_Log has priced lines"
    one = lines[0]
    r = quotation.suggest(data, one["customer"], [one["sku"], "NOPE1"])["items"]
    got = r[one["sku"]]
    assert got["last_sold_party"]["rate"] == d._n(one["unit_price"]) and got["hsn"] == "84314990"
    assert r["NOPE1"]["last_sold_party"] is None and r["NOPE1"]["last_cost"] is None
    # the cost: the newest In row with a supplier (TAYAL BROTHERS AE1 at 100), never a return / OLD STOCK
    assert quotation.suggest(data, "", ["AE1"])["items"]["AE1"]["last_cost"]["supplier"] == "TAYAL BROTHERS"
    assert quotation.suggest(data, "x", [])["items"] == {}
