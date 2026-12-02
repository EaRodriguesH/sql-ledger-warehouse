"""Tests verifying recursive CTE rollups, window functions, materialized views, and anomalies."""

from __future__ import annotations

from typing import Any

import psycopg

from sql_ledger_warehouse.db import ANALYTICS_DIR
from sql_ledger_warehouse.seed import refresh_materialized_views


def test_global_double_entry_balance_and_recursive_rollup(
    pg_conn: psycopg.Connection[Any],
) -> None:
    rollup_sql = (ANALYTICS_DIR / "01_chart_of_accounts_rollup.sql").read_text(encoding="utf-8")
    with pg_conn.cursor() as cur:
        cur.execute(rollup_sql)
        rows = cur.fetchall()

    by_code = {str(r[0]): (int(r[5]), int(r[6]), int(r[7])) for r in rows}

    # Global ledger balance: sum of all root debits == sum of all root credits
    root_codes = ["1", "2", "3", "4", "5"]
    total_debits = sum(by_code[c][0] for c in root_codes)
    total_credits = sum(by_code[c][1] for c in root_codes)
    assert total_debits > 0
    assert total_debits == total_credits

    # Hierarchical consistency: group 1.1 equals sum of its leaves 1.1.01 + 1.1.02
    assert by_code["1.1"][2] == by_code["1.1.01"][2] + by_code["1.1.02"][2]
    assert by_code["1"][2] == by_code["1.1"][2] + by_code["1.2"][2]


def test_window_functions_running_balance_matches_manual_cumsum(
    pg_conn: psycopg.Connection[Any],
) -> None:
    window_sql = (ANALYTICS_DIR / "02_running_balance_and_moving_avg.sql").read_text(
        encoding="utf-8"
    )
    with pg_conn.cursor() as cur:
        cur.execute(window_sql)
        rows = cur.fetchall()

    assert len(rows) > 0
    running_by_account: dict[int, int] = {}
    for row in rows:
        account_id = int(row[1])
        net_cents = int(row[3])
        sql_running = int(row[4])
        running_by_account[account_id] = running_by_account.get(account_id, 0) + net_cents
        assert sql_running == running_by_account[account_id]


def test_anomaly_query_detects_seeded_outliers(pg_conn: psycopg.Connection[Any]) -> None:
    anomaly_sql = (ANALYTICS_DIR / "03_reconciliation_and_anomalies.sql").read_text(
        encoding="utf-8"
    )
    with pg_conn.cursor() as cur:
        cur.execute(anomaly_sql)
        rows = cur.fetchall()

    detected_entry_ids = {int(r[0]) for r in rows}
    # Deterministic seed injects 95,000,000 cents outliers at journal_entry ids 101, 202, 303
    assert {101, 202, 303}.issubset(detected_entry_ids)
    for row in rows:
        assert abs(float(row[6])) > 3.0


def test_materialized_views_refresh_concurrently(test_dsn: str) -> None:
    with psycopg.connect(test_dsn) as conn:
        refresh_materialized_views(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM mv_daily_account_balances")
            r1 = cur.fetchone()
            assert r1 is not None
            daily_count = int(r1[0])
            cur.execute("SELECT COUNT(*) FROM mv_monthly_product_revenue")
            r2 = cur.fetchone()
            assert r2 is not None
            monthly_count = int(r2[0])
    assert daily_count > 0
    assert monthly_count > 0
