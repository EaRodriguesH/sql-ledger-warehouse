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
        "0005_hardening_partitions_idempotency_immutability",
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
    # 48 monthly partitions (2025-01..2028-12) + 1 default partition
    assert partition_count == 49

    with pg_conn.cursor() as cur:
        cur.execute(
            """
            EXPLAIN (FORMAT JSON)
            SELECT COUNT(*)
            FROM ledger_lines
            WHERE posted_date >= DATE '2027-03-01'
              AND posted_date <  DATE '2027-04-01'
            """
        )
        plan_row = cur.fetchone()
        assert plan_row is not None
        plan_json = str(plan_row[0])

    assert "ledger_lines_2027_03" in plan_json
    assert "ledger_lines_2025_01" not in plan_json


def test_posting_in_2027_routes_to_monthly_partition_and_function_is_idempotent(
    test_dsn: str,
) -> None:
    with psycopg.connect(test_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ensure_monthly_partitions(DATE '2027-01-01', DATE '2028-01-01')")
            created_again = cur.fetchone()
            assert created_again is not None
            assert int(created_again[0]) == 0

            cur.execute("SELECT id FROM accounts WHERE code = '1.1.01'")
            asset_row = cur.fetchone()
            cur.execute("SELECT id FROM accounts WHERE code = '4.1.01'")
            rev_row = cur.fetchone()
            assert asset_row is not None and rev_row is not None
            asset_id, rev_id = int(asset_row[0]), int(rev_row[0])

            cur.execute(
                """
                INSERT INTO journal_entries (posted_date, idempotency_key, description)
                VALUES (DATE '2027-02-14', 'test-2027-partition', 'Entry in 2027 partition')
                RETURNING id
                """
            )
            je_row = cur.fetchone()
            assert je_row is not None
            je_id = int(je_row[0])
            cur.execute(
                """
                INSERT INTO ledger_lines (
                    journal_entry_id, posted_date, account_id, side, amount_cents, currency
                )
                VALUES
                    (%s, DATE '2027-02-14', %s, 'DEBIT',  5000, 'BRL'),
                    (%s, DATE '2027-02-14', %s, 'CREDIT', 5000, 'BRL')
                """,
                (je_id, asset_id, je_id, rev_id),
            )
        conn.commit()

        with conn.cursor() as cur:
            cur.execute(
                "SELECT tableoid::regclass::TEXT FROM ledger_lines WHERE journal_entry_id = %s",
                (je_id,),
            )
            part_names = {str(r[0]) for r in cur.fetchall()}
        assert part_names == {"ledger_lines_2027_02"}
