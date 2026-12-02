"""Deterministic high-volume synthetic data seeder (>= 1M ledger lines in PostgreSQL 16)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import psycopg

from sql_ledger_warehouse.db import fetch_one_required


@dataclass(frozen=True, slots=True)
class SeedSummary:
    """Counts produced by the deterministic seed."""

    customers: int
    products: int
    accounts: int
    journal_entries: int
    ledger_lines: int
    settlement_queue_rows: int


def seed_reference_data(conn: psycopg.Connection[Any]) -> None:
    """Insert deterministic customers, products, fee schedules, and chart of accounts."""
    with conn.cursor() as cur:
        # 500 synthetic customers
        cur.execute(
            """
            INSERT INTO customers (external_ref, full_name, segment, country_code, status)
            SELECT
                'CUST-' || LPAD(g::TEXT, 5, '0'),
                'Cliente Sintetico ' || g::TEXT,
                CASE
                    WHEN g % 10 = 0 THEN 'ENTERPRISE'
                    WHEN g % 3 = 0 THEN 'SMB'
                    ELSE 'RETAIL'
                END,
                CASE WHEN g % 7 = 0 THEN 'US' ELSE 'BR' END,
                'ACTIVE'
            FROM generate_series(1, 500) AS g
            ON CONFLICT (external_ref) DO NOTHING
            """
        )

        # 8 financial products
        cur.execute(
            """
            INSERT INTO products (sku, name, category, default_fee_bps)
            VALUES
                ('PIX-INSTANT',    'Instant Transfer PIX',     'PAYMENTS', 45),
                ('CARD-CREDIT',    'Credit Card Acquiring',    'CARDS',    240),
                ('CARD-DEBIT',     'Debit Card Acquiring',     'CARDS',    120),
                ('BOLETO-STD',     'Bank Slip Collection',     'PAYMENTS', 90),
                ('FX-SPOT',        'Spot FX Conversion',       'FX',       85),
                ('WORKING-CAP',    'Working Capital Advance',  'CREDIT',   320),
                ('ESCROW-HOLD',    'Escrow Custody Account',   'TREASURY', 35),
                ('SUB-BILLING',    'Recurring Billing Engine', 'PAYMENTS', 150)
            ON CONFLICT (sku) DO NOTHING
            """
        )

        # Fee schedules per product x segment
        cur.execute(
            """
            INSERT INTO fee_schedules (
                product_id, segment, fee_bps, fixed_fee_cents, effective_from
            )
            SELECT
                p.id,
                seg.segment,
                GREATEST(10, p.default_fee_bps - seg.discount_bps),
                seg.fixed_fee_cents,
                DATE '2025-01-01'
            FROM products p
            CROSS JOIN (
                VALUES
                    ('RETAIL',     0,  150),
                    ('SMB',       25,  100),
                    ('ENTERPRISE', 50,   0)
            ) AS seg(segment, discount_bps, fixed_fee_cents)
            ON CONFLICT (product_id, segment, effective_from) DO NOTHING
            """
        )

        # Hierarchical Chart of Accounts (3 levels: Root -> Group -> Posting Leaf)
        cur.execute(
            """
            INSERT INTO accounts (code, parent_id, name, account_type, currency, is_posting_account)
            VALUES
                ('1', NULL, 'Assets',      'ASSET',     'BRL', FALSE),
                ('2', NULL, 'Liabilities', 'LIABILITY', 'BRL', FALSE),
                ('3', NULL, 'Equity',      'EQUITY',    'BRL', FALSE),
                ('4', NULL, 'Revenue',     'REVENUE',   'BRL', FALSE),
                ('5', NULL, 'Expenses',    'EXPENSE',   'BRL', FALSE)
            ON CONFLICT (code) DO NOTHING
            """
        )

        cur.execute(
            """
            INSERT INTO accounts (code, parent_id, name, account_type, currency, is_posting_account)
            SELECT v.code, p.id, v.name, v.account_type, 'BRL', FALSE
            FROM (
                VALUES
                    ('1.1', '1', 'Cash & Bank Balances',     'ASSET'),
                    ('1.2', '1', 'Acquirer Receivables',     'ASSET'),
                    ('2.1', '2', 'Merchant Payables',        'LIABILITY'),
                    ('2.2', '2', 'Tax Withholding Payables', 'LIABILITY'),
                    ('4.1', '4', 'Transaction Fee Revenue',  'REVENUE'),
                    ('5.1', '5', 'Network & Banking Costs',  'EXPENSE')
            ) AS v(code, parent_code, name, account_type)
            JOIN accounts p ON p.code = v.parent_code
            ON CONFLICT (code) DO NOTHING
            """
        )

        # 12 posting leaf accounts in BRL
        cur.execute(
            """
            INSERT INTO accounts (code, parent_id, name, account_type, currency, is_posting_account)
            SELECT v.code, p.id, v.name, v.account_type, 'BRL', TRUE
            FROM (
                VALUES
                    ('1.1.01', '1.1', 'Operating Bank BRL - Main',    'ASSET'),
                    ('1.1.02', '1.1', 'Operating Bank BRL - Reserve', 'ASSET'),
                    ('1.2.01', '1.2', 'Card Settlement Receivable',   'ASSET'),
                    ('1.2.02', '1.2', 'Boleto Clearing Receivable',   'ASSET'),
                    ('2.1.01', '2.1', 'Merchant Settlement Payable',  'LIABILITY'),
                    ('2.1.02', '2.1', 'Escrow Customer Liability',    'LIABILITY'),
                    ('2.2.01', '2.2', 'ISS / Tax Withholding',        'LIABILITY'),
                    ('4.1.01', '4.1', 'MDR & Payment Fee Revenue',    'REVENUE'),
                    ('4.1.02', '4.1', 'FX Spread Revenue',            'REVENUE'),
                    ('4.1.03', '4.1', 'Advance Interest Revenue',     'REVENUE'),
                    ('5.1.01', '5.1', 'Interchange & Scheme Fees',    'EXPENSE'),
                    ('5.1.02', '5.1', 'Bank Wire & Clearing Fees',    'EXPENSE')
            ) AS v(code, parent_code, name, account_type)
            JOIN accounts p ON p.code = v.parent_code
            ON CONFLICT (code) DO NOTHING
            """
        )
    conn.commit()


def seed_ledger_entries(
    conn: psycopg.Connection[Any],
    *,
    num_entries: int = 550_000,
    batch_size: int = 50_000,
) -> SeedSummary:
    """Deterministically generate num_entries balanced journal entries (2 * num_entries lines)."""
    seed_reference_data(conn)

    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM journal_entries")
        existing_entries = int(fetch_one_required(cur)[0])

    if existing_entries < num_entries:
        start_idx = existing_entries + 1
        while start_idx <= num_entries:
            end_idx = min(start_idx + batch_size - 1, num_entries)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    WITH posting_assets AS (
                        SELECT id, ROW_NUMBER() OVER (ORDER BY code) - 1 AS idx
                        FROM accounts
                        WHERE is_posting_account AND account_type = 'ASSET'
                    ),
                    posting_credits AS (
                        SELECT id, ROW_NUMBER() OVER (ORDER BY code) - 1 AS idx
                        FROM accounts
                        WHERE is_posting_account AND account_type IN ('REVENUE', 'LIABILITY')
                    ),
                    custs AS (
                        SELECT id, ROW_NUMBER() OVER (ORDER BY id) - 1 AS idx FROM customers
                    ),
                    prods AS (
                        SELECT id, ROW_NUMBER() OVER (ORDER BY id) - 1 AS idx FROM products
                    ),
                    counts AS (
                        SELECT
                            (SELECT COUNT(*) FROM posting_assets)  AS n_assets,
                            (SELECT COUNT(*) FROM posting_credits) AS n_credits,
                            (SELECT COUNT(*) FROM custs)           AS n_custs,
                            (SELECT COUNT(*) FROM prods)           AS n_prods
                    ),
                    gen AS (
                        SELECT
                            g AS seq_id,
                            (DATE '2025-01-01' + MOD(g * 37, 730)::INTEGER)::DATE AS posted_date,
                            MOD(g * 13, c.n_custs) AS cust_idx,
                            MOD(g * 7,  c.n_prods) AS prod_idx,
                            MOD(g * 5,  c.n_assets) AS debit_idx,
                            MOD(g * 11, c.n_credits) AS credit_idx,
                            CASE
                                WHEN g IN (101, 202, 303) THEN 95000000::BIGINT
                                ELSE (1000 + MOD(g * 7919, 250000))::BIGINT
                            END AS amount_cents,
                            (MOD(g, 33) <> 0) AS is_reconciled
                        FROM generate_series(%s::BIGINT, %s::BIGINT) AS g
                        CROSS JOIN counts c
                    ),
                    ins_je AS (
                        INSERT INTO journal_entries (
                            id, posted_date, idempotency_key, customer_id, product_id,
                            status, description
                        )
                        SELECT
                            gen.seq_id,
                            gen.posted_date,
                            'seed-je-' || gen.seq_id::TEXT,
                            cu.id,
                            pr.id,
                            'POSTED',
                            'Synthetic settlement #' || gen.seq_id::TEXT
                        FROM gen
                        JOIN custs cu ON cu.idx = gen.cust_idx
                        JOIN prods pr ON pr.idx = gen.prod_idx
                        RETURNING id, posted_date
                    ),
                    debit_lines AS (
                        INSERT INTO ledger_lines (
                            journal_entry_id, posted_date, account_id, side,
                            amount_cents, currency, reconciled, reconciled_at
                        )
                        SELECT
                            gen.seq_id,
                            gen.posted_date,
                            pa.id,
                            'DEBIT',
                            gen.amount_cents,
                            'BRL',
                            gen.is_reconciled,
                            CASE WHEN gen.is_reconciled THEN NOW() ELSE NULL END
                        FROM gen
                        JOIN ins_je
                          ON ins_je.id = gen.seq_id
                         AND ins_je.posted_date = gen.posted_date
                        JOIN posting_assets pa ON pa.idx = gen.debit_idx
                    )
                    INSERT INTO ledger_lines (
                        journal_entry_id, posted_date, account_id, side,
                        amount_cents, currency, reconciled, reconciled_at
                    )
                    SELECT
                        gen.seq_id,
                        gen.posted_date,
                        pc.id,
                        'CREDIT',
                        gen.amount_cents,
                        'BRL',
                        gen.is_reconciled,
                        CASE WHEN gen.is_reconciled THEN NOW() ELSE NULL END
                    FROM gen
                    JOIN ins_je ON ins_je.id = gen.seq_id AND ins_je.posted_date = gen.posted_date
                    JOIN posting_credits pc ON pc.idx = gen.credit_idx
                    """,
                    (start_idx, end_idx),
                )
            conn.commit()
            start_idx = end_idx + 1

        # Advance identity sequence past explicitly inserted seed IDs
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT setval(
                    pg_get_serial_sequence('journal_entries', 'id'),
                    COALESCE((SELECT MAX(id) FROM journal_entries), 1),
                    TRUE
                )
                """
            )
            cur.execute(
                """
                INSERT INTO settlement_queue (journal_entry_id, posted_date, status)
                SELECT id, posted_date, 'PENDING'
                FROM journal_entries
                ORDER BY id ASC
                LIMIT 200
                ON CONFLICT DO NOTHING
                """
            )
        conn.commit()

    refresh_materialized_views(conn)
    with conn.cursor() as cur:
        cur.execute("ANALYZE")
    conn.commit()

    return get_counts(conn)


def refresh_materialized_views(conn: psycopg.Connection[Any]) -> None:
    """Refresh analytical materialized views concurrently (non-blocking reads)."""
    prev_autocommit = conn.autocommit
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_daily_account_balances")
            cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_monthly_product_revenue")
    finally:
        conn.autocommit = prev_autocommit


def get_counts(conn: psycopg.Connection[Any]) -> SeedSummary:
    """Fetch exact row counts across core tables."""
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM customers")
        customers = int(fetch_one_required(cur)[0])
        cur.execute("SELECT COUNT(*) FROM products")
        products = int(fetch_one_required(cur)[0])
        cur.execute("SELECT COUNT(*) FROM accounts")
        accounts = int(fetch_one_required(cur)[0])
        cur.execute("SELECT COUNT(*) FROM journal_entries")
        journal_entries = int(fetch_one_required(cur)[0])
        cur.execute("SELECT COUNT(*) FROM ledger_lines")
        ledger_lines = int(fetch_one_required(cur)[0])
        cur.execute("SELECT COUNT(*) FROM settlement_queue")
        queue_rows = int(fetch_one_required(cur)[0])

    return SeedSummary(
        customers=customers,
        products=products,
        accounts=accounts,
        journal_entries=journal_entries,
        ledger_lines=ledger_lines,
        settlement_queue_rows=queue_rows,
    )
