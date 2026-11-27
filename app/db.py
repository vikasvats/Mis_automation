"""PostgreSQL connection helper (psycopg 3)."""

from __future__ import annotations

import psycopg
from psycopg.rows import dict_row

from app.config import get_settings


class DatabaseNotConfigured(RuntimeError):
    pass


def connect() -> psycopg.Connection:
    url = get_settings().database_url
    if not url:
        raise DatabaseNotConfigured("DATABASE_URL is not set. Copy .env.example to .env and fill it in.")
    return psycopg.connect(url, row_factory=dict_row)
