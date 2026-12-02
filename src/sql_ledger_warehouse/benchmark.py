"""Real EXPLAIN (ANALYZE, BUFFERS) benchmark runner before/after performance indexes."""

from __future__ import annotations

import platform
import statistics
from dataclasses import dataclass
from typing import Any

import psycopg

from sql_ledger_warehouse.db import MIGRATIONS_DIR, fetch_one_required


@dataclass(frozen=True, slots=True)
class QueryBenchmarkResult:
    """Measured EXPLAIN ANALYZE metrics before and after indexes."""

    name: str
    index_type: str
    before_median_ms: float
    after_median_ms: float
    speedup: float
    before_buffers: int
    after_buffers: int
    before_scan_types: list[str]
    after_scan_types: list[str]


def _collect_node_types(plan: dict[str, Any], out: list[str]) -> None:
    node_type = str(plan.get("Node Type", ""))
    if "Scan" in node_type and node_type not in out:
        out.append(node_type)
    for child in plan.get("Plans", []):
        if isinstance(child, dict):
            _collect_node_types(child, out)


def _run_explain_median(
    conn: psycopg.Connection[Any],
    sql: str,
    params: tuple[Any, ...],
    *,
    warmups: int = 2,
    runs: int = 5,
) -> tuple[float, int, list[str]]:
    explain_sql = f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}"
    times: list[float] = []
    buffers_list: list[int] = []
    scan_types: list[str] = []

    for i in range(warmups + runs):
        with conn.cursor() as cur:
            cur.execute(explain_sql, params)
            payload = fetch_one_required(cur)[0]
        root = payload[0]
        exec_ms = float(root["Execution Time"])
        plan = root["Plan"]
        total_buffers = int(plan.get("Shared Hit Blocks", 0)) + int(
            plan.get("Shared Read Blocks", 0)
        )
        if i >= warmups:
            times.append(exec_ms)
            buffers_list.append(total_buffers)
            if not scan_types:
                _collect_node_types(plan, scan_types)

    return round(statistics.median(times), 3), int(statistics.median(buffers_list)), scan_types


def run_index_benchmarks(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    """Measure Q1/Q2/Q3 without 0004 indexes, then apply 0004 indexes + ANALYZE and re-measure."""
    with conn.cursor() as cur:
        cur.execute("SELECT version()")
        pg_version = str(fetch_one_required(cur)[0])
        cur.execute("SELECT COUNT(*) FROM journal_entries")
        je_count = int(fetch_one_required(cur)[0])
        cur.execute("SELECT COUNT(*) FROM ledger_lines")
        ll_count = int(fetch_one_required(cur)[0])
        cur.execute("SELECT id FROM accounts WHERE code = '1.1.01'")
        target_account_id = int(fetch_one_required(cur)[0])

    queries: list[tuple[str, str, str, tuple[Any, ...]]] = [
        (
            "Q1_covering_account_balance_90d",
            "Covering index (INCLUDE)",
            """
            SELECT
                currency,
                SUM(CASE WHEN side = 'DEBIT' THEN amount_cents ELSE -amount_cents END) AS net_cents
            FROM ledger_lines
            WHERE account_id = %s
              AND posted_date >= DATE '2026-07-01'
              AND posted_date <  DATE '2026-10-01'
            GROUP BY currency
            """,
            (target_account_id,),
        ),
        (
            "Q2_partial_unreconciled_queue_30d",
            "Partial index (WHERE NOT reconciled)",
            """
            SELECT id, journal_entry_id, posted_date, amount_cents
            FROM ledger_lines
            WHERE NOT reconciled
              AND posted_date >= DATE '2026-09-01'
              AND posted_date <  DATE '2026-10-01'
              AND account_id = %s
            ORDER BY posted_date, id
            LIMIT 100
            """,
            (target_account_id,),
        ),
        (
            "Q3_composite_running_balance_quarter",
            "Composite index (account_id, posted_date, id)",
            """
            SELECT
                posted_date,
                id,
                SUM(CASE WHEN side = 'DEBIT' THEN amount_cents ELSE -amount_cents END) OVER (
                    ORDER BY posted_date, id
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                ) AS running_balance_cents
            FROM ledger_lines
            WHERE account_id = %s
              AND posted_date >= DATE '2026-04-01'
              AND posted_date <  DATE '2026-07-01'
            ORDER BY posted_date, id
            LIMIT 500
            """,
            (target_account_id,),
        ),
    ]

    # 1. Drop performance indexes (from 0004) temporarily to measure BEFORE baseline cleanly,
    #    always restoring them inside finally so interrupted runs never leave indexes missing.
    idx_sql = (MIGRATIONS_DIR / "0004_performance_indexes.sql").read_text(encoding="utf-8")
    before_metrics: dict[str, tuple[float, int, list[str]]] = {}

    with conn.cursor() as cur:
        cur.execute("DROP INDEX IF EXISTS ix_ledger_lines_account_date_id")
        cur.execute("DROP INDEX IF EXISTS ix_ledger_lines_unreconciled_date")
        cur.execute("DROP INDEX IF EXISTS ix_ledger_lines_account_date_covering")
        cur.execute("DROP INDEX IF EXISTS ix_settlement_queue_pending")
        cur.execute("ANALYZE ledger_lines")
    conn.commit()

    try:
        for name, _idx_type, sql, params in queries:
            before_metrics[name] = _run_explain_median(conn, sql, params)
    finally:
        # 2. Always restore 0004_performance_indexes.sql
        with conn.cursor() as cur:
            cur.execute(idx_sql)
        conn.commit()

    prev_autocommit = conn.autocommit
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("VACUUM ANALYZE ledger_lines")
    finally:
        conn.autocommit = prev_autocommit

    results: list[QueryBenchmarkResult] = []
    for name, idx_type, sql, params in queries:
        b_ms, b_buf, b_scans = before_metrics[name]
        a_ms, a_buf, a_scans = _run_explain_median(conn, sql, params)
        speedup = round(b_ms / a_ms, 2) if a_ms > 0 else 0.0
        results.append(
            QueryBenchmarkResult(
                name=name,
                index_type=idx_type,
                before_median_ms=b_ms,
                after_median_ms=a_ms,
                speedup=speedup,
                before_buffers=b_buf,
                after_buffers=a_buf,
                before_scan_types=b_scans,
                after_scan_types=a_scans,
            )
        )

    return {
        "postgres_version": pg_version,
        "platform": platform.platform(),
        "processor": platform.processor(),
        "journal_entries": je_count,
        "ledger_lines": ll_count,
        "benchmarks": [
            {
                "name": r.name,
                "index_type": r.index_type,
                "before_median_ms": r.before_median_ms,
                "after_median_ms": r.after_median_ms,
                "speedup": r.speedup,
                "before_buffers": r.before_buffers,
                "after_buffers": r.after_buffers,
                "before_scan_types": r.before_scan_types,
                "after_scan_types": r.after_scan_types,
            }
            for r in results
        ],
    }
