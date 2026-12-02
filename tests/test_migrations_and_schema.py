"""Tests for migration idempotency, checksum protection, and declarative range partitioning."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest

from sql_ledger_warehouse.migrator import (
    MigrationChecksumError,
    apply_migrations,
    get_applied_migrations,
)


def test_migrations_are_idempotent(pg_conn: psycopg.Connection[Any]) -> None:
    newly = apply_migrations(pg_conn)
    assert newly == []
    applied = get_applied_migrations(pg_conn)
    assert sorted(applied.keys()) == [
        "0001_oltp_core",
        "0002_invariants_and_triggers",
        "0003_analytical_layer",
        "0004_performance_indexes",
    ]


def test_migration_checksum_mismatch_raises(
    pg_conn: psycopg.Connection[Any], tmp_path: Path
) -> None:
    tampered = tmp_path / "0001_oltp_core.sql"
    tampered.write_text("-- tampered migration\nSELECT 1;\n", encoding="utf-8")
    with pytest.raises(MigrationChecksumError, match="Checksum mismatch"):
        apply_migrations(pg_conn, migrations_dir=tmp_path)


def test_monthly_partitions_exist_and_prune_on_posted_date(
    pg_conn: psycopg.Connection[Any],
) -> None:
    with pg_conn.cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*)
            FROM pg_inherits
            WHERE inhparent = 'ledger_lines'::regclass
            """
        )
        row = cur.fetchone()
        assert row is not None
        partition_count = int(row[0])
    # 24 monthly partitions (2025-01..2026-12) + 1 default partition
    assert partition_count == 25

    with pg_conn.cursor() as cur:
        cur.execute(
            """
            EXPLAIN (FORMAT JSON)
            SELECT COUNT(*)
            FROM ledger_lines
            WHERE posted_date >= DATE '2026-03-01'
              AND posted_date <  DATE '2026-04-01'
            """
        )
        plan_row = cur.fetchone()
        assert plan_row is not None
        plan_json = str(plan_row[0])

    assert "ledger_lines_2026_03" in plan_json
    assert "ledger_lines_2025_01" not in plan_json
