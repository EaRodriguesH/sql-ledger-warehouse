"""Pytest fixtures providing an isolated PostgreSQL 16 test database."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest

from sql_ledger_warehouse.db import get_database_url
from sql_ledger_warehouse.migrator import apply_migrations
from sql_ledger_warehouse.seed import seed_ledger_entries


def _replace_db_name(dsn: str, new_db: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{new_db}"))


@pytest.fixture(scope="session")
def test_dsn() -> Iterator[str]:
    base_dsn = get_database_url()
    admin_dsn = _replace_db_name(base_dsn, "postgres")
    test_db = "ledger_warehouse_test"
    target_dsn = _replace_db_name(base_dsn, test_db)

    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn, admin_conn.cursor() as cur:
        cur.execute(
            """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
            (test_db,),
        )
        cur.execute(f"DROP DATABASE IF EXISTS {test_db}")
        cur.execute(f"CREATE DATABASE {test_db}")

    with psycopg.connect(target_dsn) as conn:
        apply_migrations(conn)
        seed_ledger_entries(conn, num_entries=2_000, batch_size=2_000)

    yield target_dsn

    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn, admin_conn.cursor() as cur:
        cur.execute(
            """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
            (test_db,),
        )
        cur.execute(f"DROP DATABASE IF EXISTS {test_db}")


@pytest.fixture()
def pg_conn(test_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(test_dsn) as conn:
        yield conn
        conn.rollback()
