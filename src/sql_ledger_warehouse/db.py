"""PostgreSQL connection helpers and project paths."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import psycopg

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "sql" / "migrations"
ANALYTICS_DIR = REPO_ROOT / "sql" / "analytics"

DEFAULT_DATABASE_URL = "postgresql://ledger:ledger_dev_only@127.0.0.1:5435/ledger_warehouse"


def get_database_url() -> str:
    """Resolve PostgreSQL connection URL from environment or local compose default."""
    return os.environ.get("SLW_DATABASE_URL", DEFAULT_DATABASE_URL)


def connect(dsn: str | None = None, *, autocommit: bool = False) -> psycopg.Connection[Any]:
    """Open a psycopg 3 connection to PostgreSQL."""
    return psycopg.connect(dsn or get_database_url(), autocommit=autocommit)


def fetch_one_required(cur: psycopg.Cursor[Any]) -> tuple[Any, ...]:
    """Fetch a single required row from a cursor, raising RuntimeError if absent."""
    row = cur.fetchone()
    if row is None:
        raise RuntimeError("Expected a single result row from PostgreSQL query, got None.")
    return tuple(row)
