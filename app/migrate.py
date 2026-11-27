"""Minimal SQL migration runner.

Applies migrations/NNN_name.sql files in order, each in its own transaction,
and records them in schema_migrations so each runs only once.

    python -m app.migrate
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

log = logging.getLogger("migrate")

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def migrate(conn, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations. Returns the versions applied."""
    with conn.transaction():
        conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                   version    TEXT PRIMARY KEY,
                   applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"""
        )
    applied_now: list[str] = []
    done = {r["version"] if isinstance(r, dict) else r[0]
            for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    conn.commit()
    for path in sorted(migrations_dir.glob("*.sql")):
        version = path.stem
        if version in done:
            continue
        log.info("Applying migration %s", version)
        try:
            with conn.transaction():
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
        except Exception as exc:
            raise RuntimeError(f"Migration {version} failed and was rolled back: {exc}") from exc
        applied_now.append(version)
    return applied_now


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from app.db import connect

    with connect() as conn:
        applied = migrate(conn)
    print(f"Applied: {applied}" if applied else "Database is up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
