"""Shared fixtures. Database tests use a separate database (quotations_test by
default, or TEST_DATABASE_URL) and are skipped if PostgreSQL isn't running."""

import os

os.environ.setdefault("AUTO_SYNC", "off")  # tests never start the background sheet sync
os.environ["AUTH_REQUIRED"] = "off"        # the feature tests call the API directly; tests/test_auth.py turns it on
os.environ["READ_ONLY"] = "no"             # the VPS test copy's .env says yes; the tests save (test_auth.py checks yes)

import psycopg  # noqa: E402
import pytest
from psycopg.rows import dict_row

from app.config import get_settings
from app.migrate import migrate


def _test_db_url() -> str | None:
    if os.getenv("TEST_DATABASE_URL"):
        return os.environ["TEST_DATABASE_URL"]
    base = get_settings().database_url
    return base.rsplit("/", 1)[0] + "/quotations_test" if base else None


@pytest.fixture(scope="session")
def test_db_url():
    url = _test_db_url()
    if not url:
        pytest.skip("DATABASE_URL not set; skipping database tests")
    admin_url, name = url.rsplit("/", 1)
    try:
        with psycopg.connect(admin_url + "/postgres", autocommit=True, connect_timeout=3) as admin:
            if not admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
                admin.execute(f'CREATE DATABASE "{name}"')
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not reachable (is Docker running?): {exc}")
    with psycopg.connect(url, row_factory=dict_row) as conn:
        migrate(conn)
    return url


@pytest.fixture
def db(test_db_url):
    """A clean database connection for one test."""
    conn = psycopg.connect(test_db_url, row_factory=dict_row)
    conn.execute("TRUNCATE products, corrections, import_runs, import_errors, raw_import, orders, import_entries, "
                 "party_settings, import_history, product_stock, sync_status, stock_moves, order_log_lines, "
                 "order_line_decisions, purchase_requests, local_purchase_entries, picklists, sheet_dropdowns, "
                 "users, sessions, auth_log, activity_log, tally_entries, sheet_edits, bom_change_log, bom_changes, bom_lines, bom_imports, bom_kits, sheet_changes, quotations, quote_counters, quote_party_terms, quote_client_parts, price_list, price_list_log, part_aliases, aee_rules, aee_rule_examples, reorder_orders, "
                 "order_replacements, order_returns, past_stock_moves, deleted_rows, warehouse_picks, user_warehouses "
                 "RESTART IDENTITY CASCADE")
    conn.execute("DELETE FROM warehouses WHERE wa_group = ''")     # the two first ones stay
    conn.commit()
    from app.search import clear_replacement_index
    clear_replacement_index()  # the REPL. NO. cache must not carry products over from another test
    from app.dashboard import _cache
    _cache.clear()             # Orders Dashboard / Shortages results kept between requests
    yield conn
    conn.rollback()
    conn.close()
