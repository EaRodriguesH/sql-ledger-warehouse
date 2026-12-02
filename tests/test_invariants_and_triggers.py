"""Tests proving database-enforced double-entry invariants, immutability, and audit triggers."""

from __future__ import annotations

from datetime import date
from typing import Any

import psycopg
import pytest


def _account_id(conn: psycopg.Connection[Any], code: str) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM accounts WHERE code = %s", (code,))
        row = cur.fetchone()
        assert row is not None
        return int(row[0])


def test_balanced_multi_line_journal_entry_commits(test_dsn: str) -> None:
    with psycopg.connect(test_dsn) as conn:
        asset_id = _account_id(conn, "1.1.01")
        rev_id = _account_id(conn, "4.1.01")
        tax_id = _account_id(conn, "2.2.01")

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO journal_entries (posted_date, idempotency_key, description)
                VALUES (%s, %s, %s)
                RETURNING id
                """,
                (date(2026, 6, 15), "test-balanced-3lines", "Balanced 3-line entry"),
            )
            row = cur.fetchone()
            assert row is not None
            je_id = int(row[0])
            cur.execute(
                """
                INSERT INTO ledger_lines (
                    journal_entry_id, posted_date, account_id, side, amount_cents, currency
                )
                VALUES
                    (%s, %s, %s, 'DEBIT',  10000, 'BRL'),
                    (%s, %s, %s, 'CREDIT',  9500, 'BRL'),
                    (%s, %s, %s, 'CREDIT',   500, 'BRL')
                """,
                (
                    je_id,
                    date(2026, 6, 15),
                    asset_id,
                    je_id,
                    date(2026, 6, 15),
                    rev_id,
                    je_id,
                    date(2026, 6, 15),
                    tax_id,
                ),
            )
        conn.commit()


def test_unbalanced_journal_entry_rejected_at_commit(test_dsn: str) -> None:
    with psycopg.connect(test_dsn) as conn:
        asset_id = _account_id(conn, "1.1.01")
        rev_id = _account_id(conn, "4.1.01")

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO journal_entries (posted_date, idempotency_key, description)
                VALUES (%s, %s, %s)
                RETURNING id
                """,
                (date(2026, 6, 16), "test-unbalanced", "Unbalanced entry"),
            )
            row = cur.fetchone()
            assert row is not None
            je_id = int(row[0])
            cur.execute(
                """
                INSERT INTO ledger_lines (
                    journal_entry_id, posted_date, account_id, side, amount_cents, currency
                )
                VALUES
                    (%s, %s, %s, 'DEBIT',  10000, 'BRL'),
                    (%s, %s, %s, 'CREDIT',  9999, 'BRL')
                """,
                (je_id, date(2026, 6, 16), asset_id, je_id, date(2026, 6, 16), rev_id),
            )
        with pytest.raises(psycopg.errors.CheckViolation, match="debits"):
            conn.commit()
        conn.rollback()


def test_empty_journal_entry_and_synthetic_account_rejected(test_dsn: str) -> None:
    with psycopg.connect(test_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO journal_entries (posted_date, idempotency_key, description)
                VALUES (%s, %s, %s)
                """,
                (date(2026, 6, 17), "test-empty-je", "Header without lines"),
            )
        with pytest.raises(psycopg.errors.CheckViolation, match="requires at least 2 lines"):
            conn.commit()
        conn.rollback()

    with psycopg.connect(test_dsn) as conn:
        synthetic_root_id = _account_id(conn, "1")
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO journal_entries (posted_date, idempotency_key, description)
                VALUES (%s, %s, %s)
                RETURNING id
                """,
                (date(2026, 6, 17), "test-synth-acct", "Attempt posting to root node"),
            )
            row = cur.fetchone()
            assert row is not None
            je_id = int(row[0])
            with pytest.raises(psycopg.errors.CheckViolation, match="synthetic/non-posting"):
                cur.execute(
                    """
                    INSERT INTO ledger_lines (
                        journal_entry_id, posted_date, account_id, side, amount_cents, currency
                    )
                    VALUES (%s, %s, %s, 'DEBIT', 5000, 'BRL')
                    """,
                    (je_id, date(2026, 6, 17), synthetic_root_id),
                )
        conn.rollback()


def test_immutability_blocks_amount_edit_and_delete_but_allows_reconciliation(
    test_dsn: str,
) -> None:
    with psycopg.connect(test_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, posted_date FROM ledger_lines WHERE NOT reconciled LIMIT 1")
            row = cur.fetchone()
            assert row is not None
            line_id, posted_date = int(row[0]), row[1]

            # Mutating amount_cents is forbidden
            with pytest.raises(psycopg.errors.CheckViolation, match="immutable"):
                cur.execute(
                    "UPDATE ledger_lines SET amount_cents = amount_cents + 1 "
                    "WHERE id = %s AND posted_date = %s",
                    (line_id, posted_date),
                )
        conn.rollback()

        # Deleting a posted ledger line is forbidden
        with (
            conn.cursor() as cur,
            pytest.raises(psycopg.errors.CheckViolation, match="immutable"),
        ):
            cur.execute(
                "DELETE FROM ledger_lines WHERE id = %s AND posted_date = %s",
                (line_id, posted_date),
            )
        conn.rollback()

        # Updating reconciliation status IS allowed
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ledger_lines
                   SET reconciled = TRUE, reconciled_at = NOW()
                 WHERE id = %s AND posted_date = %s
                """,
                (line_id, posted_date),
            )
        conn.commit()


def test_audit_trigger_captures_account_mutations(test_dsn: str) -> None:
    with psycopg.connect(test_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO accounts (
                    code, parent_id, name, account_type, currency, is_posting_account
                )
                SELECT '1.1.99', id, 'Audit Test Account', 'ASSET', 'BRL', TRUE
                FROM accounts WHERE code = '1.1'
                RETURNING id
                """
            )
            acct_row = cur.fetchone()
            assert acct_row is not None
            acct_id = int(acct_row[0])
            cur.execute(
                "UPDATE accounts SET name = 'Audit Test Account Renamed' WHERE id = %s",
                (acct_id,),
            )
        conn.commit()

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT operation, old_data->>'name', new_data->>'name'
                FROM audit_log
                WHERE table_name = 'accounts' AND record_pk = %s
                ORDER BY id ASC
                """,
                (str(acct_id),),
            )
            rows = cur.fetchall()

    assert len(rows) == 2
    assert rows[0] == ("INSERT", None, "Audit Test Account")
    assert rows[1] == ("UPDATE", "Audit Test Account", "Audit Test Account Renamed")


def test_global_idempotency_key_blocks_duplicate_across_different_dates(test_dsn: str) -> None:
    with psycopg.connect(test_dsn) as conn:
        asset_id = _account_id(conn, "1.1.01")
        rev_id = _account_id(conn, "4.1.01")

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO journal_entries (posted_date, idempotency_key, description)
                VALUES (DATE '2026-07-01', 'global-idem-key-01', 'First posting')
                RETURNING id
                """
            )
            row = cur.fetchone()
            assert row is not None
            je_id = int(row[0])
            cur.execute(
                """
                INSERT INTO ledger_lines (
                    journal_entry_id, posted_date, account_id, side, amount_cents, currency
                )
                VALUES
                    (%s, DATE '2026-07-01', %s, 'DEBIT',  2000, 'BRL'),
                    (%s, DATE '2026-07-01', %s, 'CREDIT', 2000, 'BRL')
                """,
                (je_id, asset_id, je_id, rev_id),
            )
        conn.commit()

        # Re-using the exact same idempotency_key on a DIFFERENT posted_date must fail (23505)
        with (
            conn.cursor() as cur,
            pytest.raises(psycopg.errors.UniqueViolation),
        ):
            cur.execute(
                """
                INSERT INTO journal_entries (posted_date, idempotency_key, description)
                VALUES (DATE '2026-08-15', 'global-idem-key-01', 'Duplicate on another date')
                """
            )
        conn.rollback()


def test_hardened_immutability_blocks_id_created_at_unreconcile_truncate_and_reversed(
    test_dsn: str,
) -> None:
    with psycopg.connect(test_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, posted_date FROM ledger_lines WHERE reconciled = TRUE LIMIT 1")
            row = cur.fetchone()
            assert row is not None
            line_id, posted_date = int(row[0]), row[1]

        # 1. Updating id is blocked
        with (
            conn.cursor() as cur,
            pytest.raises(psycopg.errors.CheckViolation, match="immutable"),
        ):
            cur.execute(
                "UPDATE ledger_lines SET id = id + 999999 WHERE id = %s AND posted_date = %s",
                (line_id, posted_date),
            )
        conn.rollback()

        # 2. Updating created_at is blocked
        with (
            conn.cursor() as cur,
            pytest.raises(psycopg.errors.CheckViolation, match="immutable"),
        ):
            cur.execute(
                "UPDATE ledger_lines SET created_at = NOW() - INTERVAL '10 days' "
                "WHERE id = %s AND posted_date = %s",
                (line_id, posted_date),
            )
        conn.rollback()

        # 3. Unreconciling (TRUE -> FALSE) is blocked
        with (
            conn.cursor() as cur,
            pytest.raises(psycopg.errors.CheckViolation, match="unreconcile"),
        ):
            cur.execute(
                "UPDATE ledger_lines SET reconciled = FALSE, reconciled_at = NULL "
                "WHERE id = %s AND posted_date = %s",
                (line_id, posted_date),
            )
        conn.rollback()

        # 4. TRUNCATE on parent and on child partition is blocked
        with (
            conn.cursor() as cur,
            pytest.raises(psycopg.errors.CheckViolation, match="TRUNCATE is forbidden"),
        ):
            cur.execute("TRUNCATE ledger_lines")
        conn.rollback()

        with (
            conn.cursor() as cur,
            pytest.raises(psycopg.errors.CheckViolation, match="TRUNCATE is forbidden"),
        ):
            cur.execute("TRUNCATE ledger_lines_2026_01")
        conn.rollback()

        # 5. Inserting lines into a REVERSED journal entry is blocked
        asset_id = _account_id(conn, "1.1.01")
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO journal_entries (posted_date, idempotency_key, status, description)
                VALUES (DATE '2026-07-02', 'test-reversed-entry', 'REVERSED', 'Already reversed')
                RETURNING id
                """
            )
            rev_je_row = cur.fetchone()
            assert rev_je_row is not None
            rev_je_id = int(rev_je_row[0])
            with pytest.raises(psycopg.errors.CheckViolation, match="REVERSED"):
                cur.execute(
                    """
                    INSERT INTO ledger_lines (
                        journal_entry_id, posted_date, account_id, side, amount_cents, currency
                    )
                    VALUES (%s, DATE '2026-07-02', %s, 'DEBIT', 1000, 'BRL')
                    """,
                    (rev_je_id, asset_id),
                )
        conn.rollback()
