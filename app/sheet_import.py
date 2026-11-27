"""One-way, READ-ONLY import: Google Sheet -> PostgreSQL.

The Google Sheet is never modified. Only the `spreadsheets.readonly` scope is
requested and only HTTP GET is used. Do not add write code here.

CLI:
    python -m app.sheet_import            # import from the configured Google Sheet
    python -m app.sheet_import --csv FILE # import from a local CSV (for testing)
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from app.config import Settings, get_settings
from app.utils import clean_text, normalize_part_number, row_hash

log = logging.getLogger("sheet_import")

# Read-only. Never change this to a read/write scope.
READONLY_SCOPES = ("https://www.googleapis.com/auth/spreadsheets.readonly",)
SHEETS_VALUES_URL = "https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{range}"
PUBLIC_CSV_URL = "https://docs.google.com/spreadsheets/d/{sheet_id}/export"


class SheetNotConfigured(RuntimeError):
    pass


class SheetFormatError(ValueError):
    pass


@dataclass
class ParsedProduct:
    row_number: int
    part_number: str
    part_number_norm: str
    description: str | None
    sku: str | None
    unit: str | None
    extra: dict[str, str]
    row_hash: str


@dataclass
class RowError:
    row_number: int
    message: str
    raw: dict[str, Any]


@dataclass
class ParseResult:
    products: list[ParsedProduct] = field(default_factory=list)
    errors: list[RowError] = field(default_factory=list)
    raw_rows: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    empty_rows: int = 0
    key_by: str = "sku"  # "sku" when the sheet has a SKU column, else "part_number"

    def key(self, p: ParsedProduct) -> str:
        return p.sku.upper() if self.key_by == "sku" else p.part_number_norm


# --------------------------------------------------------------------------- #
# Reading                                                                      #
# --------------------------------------------------------------------------- #

def fetch_sheet_rows(settings: Settings | None = None) -> list[list[str]]:
    """Read all values from the Google Sheet. Read-only in both access modes."""
    settings = settings or get_settings()
    if not settings.sheet_configured:
        raise SheetNotConfigured(
            "Google Sheet is not connected yet. Set GOOGLE_SHEET_ID in .env "
            "(and GOOGLE_APPLICATION_CREDENTIALS for service_account access). See README."
        )
    if settings.google_sheet_access == "public_link":
        return _fetch_public_csv(settings)
    if settings.google_sheet_access != "service_account":
        raise SheetNotConfigured(
            f"GOOGLE_SHEET_ACCESS must be 'public_link' or 'service_account', got '{settings.google_sheet_access}'."
        )
    return _fetch_with_service_account(settings)


def _fetch_public_csv(settings: Settings) -> list[list[str]]:
    """Download one tab as CSV from a sheet shared as 'Anyone with the link: Viewer' (GET only)."""
    import requests

    url = PUBLIC_CSV_URL.format(sheet_id=settings.google_sheet_id)
    resp = requests.get(url, params={"format": "csv", "gid": settings.google_sheet_gid}, timeout=120)
    content_type = resp.headers.get("Content-Type", "")
    if resp.status_code != 200 or "text/csv" not in content_type:
        raise RuntimeError(
            f"Could not download the sheet (HTTP {resp.status_code}, {content_type or 'no content type'}). "
            "Check the sheet is shared as 'Anyone with the link: Viewer' and GOOGLE_SHEET_GID is the right tab."
        )
    resp.encoding = "utf-8"
    return list(csv.reader(io.StringIO(resp.text.lstrip("﻿"))))


def _fetch_with_service_account(settings: Settings) -> list[list[str]]:
    # Imported lazily so tests and CSV imports don't need Google libraries loaded.
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_file(
        settings.google_credentials_file, scopes=list(READONLY_SCOPES)
    )
    session = AuthorizedSession(creds)
    url = SHEETS_VALUES_URL.format(sheet_id=settings.google_sheet_id, range=settings.google_sheet_range)
    resp = session.get(url, params={"valueRenderOption": "FORMATTED_VALUE"}, timeout=60)
    if resp.status_code != 200:
        raise RuntimeError(f"Google Sheets API error {resp.status_code}: {resp.text[:500]}")
    return resp.json().get("values", [])


def read_csv_rows(path: str | Path) -> list[list[str]]:
    """Read a local CSV exported from the sheet (for testing without Google)."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return [row for row in csv.reader(fh)]


# --------------------------------------------------------------------------- #
# Parsing (pure, no I/O)                                                       #
# --------------------------------------------------------------------------- #

def _headers(header_row: list[Any]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for i, h in enumerate(header_row):
        name = clean_text(h) or f"column_{i + 1}"
        key = name.lower()
        if key in seen:
            seen[key] += 1
            name = f"{name}_{seen[key]}"
        else:
            seen[key] = 1
        out.append(name)
    return out


def parse_sheet(rows: list[list[Any]], settings: Settings | None = None) -> ParseResult:
    """Turn raw sheet rows (first row = headers) into validated products.

    Row numbers match the sheet (header is row 1, first data row is row 2).
    With a SKU column (your item list), each SKU is one product: part numbers may repeat
    (the same part at two locations) or be blank. Rows without a SKU and repeated SKUs are
    reported as errors; the first occurrence wins.
    Without a SKU column, the part number identifies the product (blank / repeated = error).
    """
    settings = settings or get_settings()
    result = ParseResult()
    if not rows:
        raise SheetFormatError("The sheet is empty (no header row).")

    headers = _headers(rows[0])
    index = {h.lower(): i for i, h in enumerate(headers)}

    def col(name: str) -> int | None:
        return index.get(name.strip().lower())

    pn_idx = col(settings.col_part_number)
    if pn_idx is None:
        raise SheetFormatError(
            f"Part number column '{settings.col_part_number}' not found. "
            f"Headers in sheet: {headers}. Set SHEET_COL_PART_NUMBER in .env."
        )
    desc_idx, sku_idx, unit_idx = col(settings.col_description), col(settings.col_sku), col(settings.col_unit)
    mapped = {i for i in (pn_idx, desc_idx, sku_idx, unit_idx) if i is not None}
    result.key_by = "sku" if sku_idx is not None else "part_number"

    seen: dict[str, int] = {}
    for offset, row in enumerate(rows[1:]):
        row_number = offset + 2
        cells = list(row) + [""] * (len(headers) - len(row))
        raw = {headers[i]: cells[i] for i in range(len(headers))}

        if all(clean_text(c) is None for c in cells):
            result.empty_rows += 1
            continue
        result.raw_rows.append((row_number, raw))

        def get(i: int | None) -> str | None:
            return clean_text(cells[i]) if i is not None else None

        part_number = get(pn_idx)
        norm = normalize_part_number(part_number)
        sku = get(sku_idx)
        if result.key_by == "sku":
            if sku is None:
                result.errors.append(RowError(row_number, "Missing SKU code", raw))
                continue
            key, label = sku.upper(), f"SKU '{sku}'"
            if norm is None:  # an item without a part number: found by SKU / description
                part_number, norm = "", ""
        else:
            if norm is None:
                result.errors.append(RowError(row_number, "Missing part number", raw))
                continue
            key, label = norm, f"part number '{part_number}'"
        if key in seen:
            result.errors.append(RowError(row_number, f"Duplicate {label} (first seen in row {seen[key]})", raw))
            continue
        seen[key] = row_number

        extra = {
            headers[i]: clean_text(cells[i])
            for i in range(len(headers))
            if i not in mapped and clean_text(cells[i]) is not None
        }
        data = {
            "part_number": part_number,
            "description": get(desc_idx),
            "sku": get(sku_idx),
            "unit": get(unit_idx),
            "extra": extra,
        }
        result.products.append(
            ParsedProduct(row_number=row_number, part_number_norm=norm, row_hash=row_hash(data), **data)
        )
    return result


# --------------------------------------------------------------------------- #
# Writing to PostgreSQL                                                        #
# --------------------------------------------------------------------------- #

def run_import(conn, rows: list[list[Any]], source: str = "google_sheet",
               settings: Settings | None = None) -> dict[str, Any]:
    """Parse rows and sync them into `products` inside one transaction.

    - New part numbers are inserted, changed rows updated, unchanged skipped.
    - Products missing from the sheet are deactivated (is_active = false).
    - If the sheet yields zero valid products, nothing is deactivated and the
      import fails (protects against wiping data with an empty/broken sheet).
    - Only one import at a time (two people pressing Refresh together would clash).
    """
    if not conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (IMPORT_LOCK_ID,)).fetchone()["ok"]:
        conn.rollback()
        raise SheetFormatError("Another product import is running right now (someone pressed Refresh). "
                               "Wait a minute, then refresh again.")
    try:
        return _run_import(conn, rows, source, settings)
    finally:
        conn.rollback()  # end any open transaction before unlocking
        conn.execute("SELECT pg_advisory_unlock(%s)", (IMPORT_LOCK_ID,))
        conn.commit()


IMPORT_LOCK_ID = 727001  # any fixed number: the key of the "one product import at a time" lock
MAX_SHRINK = 0.9                   # an import may not drop below 90% of the products in use ...
MIN_ACTIVE_FOR_SHRINK_CHECK = 100  # ... once there are at least this many (small test lists are not checked)


def _run_import(conn, rows: list[list[Any]], source: str, settings: Settings | None) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO import_runs (source, status) VALUES (%s, 'running') RETURNING id", (source,))
        run_id = cur.fetchone()["id"]
    conn.commit()

    try:
        parsed = parse_sheet(rows, settings)
        if not parsed.products:
            raise SheetFormatError("No valid products found in the sheet; import aborted, nothing changed.")
        # A cut-off read from Google (a glitch, a half-loaded export) must never switch off thousands of
        # products: far fewer products than are active now = refused, nothing changed.
        active = conn.execute("SELECT count(*) AS n FROM products WHERE is_active").fetchone()["n"]
        conn.commit()  # end the read's transaction: the import below must be a real transaction, not a savepoint
        if active >= MIN_ACTIVE_FOR_SHRINK_CHECK and len(parsed.products) < active * MAX_SHRINK:
            raise SheetFormatError(
                f"The item list read from Google has only {len(parsed.products):,} products, but {active:,} are in use "
                "now. It looks incomplete (a Google glitch?), so nothing was changed. Try again in a few minutes; if "
                "many rows were really removed from ITEM LIST, ask for the import to be run with the check off.")

        counts = {"inserted": 0, "updated": 0, "skipped": 0, "deactivated": 0}
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO raw_import (run_id, row_number, data) VALUES (%s, %s, %s)",
                [(run_id, n, Jsonb(raw)) for n, raw in parsed.raw_rows],
            )
            # Existing product per key (SKU, or part number for a sheet without SKUs); an active row
            # is preferred, then the most recently changed one. Product ids stay the same.
            key_sql = "upper(sku)" if parsed.key_by == "sku" else "part_number_norm"
            cur.execute(f"""SELECT id, {key_sql} AS key, row_hash, is_active FROM products
                            WHERE {key_sql} IS NOT NULL ORDER BY is_active DESC, updated_at DESC, id DESC""")
            existing: dict[str, dict] = {}
            for r in cur.fetchall():
                existing.setdefault(r["key"], r)

            # Rows that won't be kept are switched off first, so a SKU is never active twice.
            keep = [existing[k]["id"] for k in (parsed.key(p) for p in parsed.products) if k in existing]
            cur.execute("UPDATE products SET is_active=false, updated_at=now() WHERE is_active AND NOT (id = ANY(%s))",
                        (keep,))
            counts["deactivated"] = cur.rowcount

            for p in parsed.products:
                old = existing.get(parsed.key(p))
                params = (p.part_number, p.description, p.sku, p.unit, Jsonb(p.extra), p.row_hash, p.part_number_norm)
                if old is None:
                    cur.execute(
                        """INSERT INTO products (part_number, description, sku, unit, extra, row_hash, part_number_norm)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                        params,
                    )
                    counts["inserted"] += 1
                elif old["row_hash"] != p.row_hash or not old["is_active"]:
                    cur.execute(
                        """UPDATE products SET part_number=%s, description=%s, sku=%s, unit=%s, extra=%s,
                                  row_hash=%s, part_number_norm=%s, is_active=true, updated_at=now()
                           WHERE id=%s""",
                        (*params, old["id"]),
                    )
                    counts["updated"] += 1
                else:
                    counts["skipped"] += 1

            cur.executemany(
                "INSERT INTO import_errors (run_id, row_number, message, data) VALUES (%s, %s, %s, %s)",
                [(run_id, e.row_number, e.message, Jsonb(e.raw)) for e in parsed.errors],
            )
            cur.execute(
                """UPDATE import_runs SET status='success', finished_at=now(), rows_read=%s,
                          inserted=%s, updated=%s, skipped=%s, deactivated=%s, error_count=%s
                   WHERE id=%s""",
                (len(parsed.raw_rows), counts["inserted"], counts["updated"], counts["skipped"],
                 counts["deactivated"], len(parsed.errors), run_id),
            )

        summary = {
            "run_id": run_id,
            "status": "success",
            "rows_read": len(parsed.raw_rows),
            **counts,
            "errors": [{"row": e.row_number, "message": e.message} for e in parsed.errors],
        }
        log.info("Import %s finished: %s", run_id, {k: v for k, v in summary.items() if k != "errors"})
        from app.search import clear_replacement_index  # here, to keep the modules independent
        clear_replacement_index()  # REPL. NO. numbers may have changed
        return summary
    except Exception as exc:
        conn.rollback()
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                "UPDATE import_runs SET status='failed', finished_at=now(), message=%s WHERE id=%s",
                (str(exc)[:2000], run_id),
            )
        log.exception("Import %s failed", run_id)
        raise


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="Read-only import from Google Sheet into PostgreSQL")
    ap.add_argument("--csv", help="Import from a local CSV file instead of Google Sheets")
    args = ap.parse_args(argv)

    from app.db import connect

    rows = read_csv_rows(args.csv) if args.csv else fetch_sheet_rows()
    with connect() as conn:
        summary = run_import(conn, rows, source=f"csv:{Path(args.csv).name}" if args.csv else "google_sheet")
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
