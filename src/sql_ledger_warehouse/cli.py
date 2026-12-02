"""Command-line entrypoint for migrations, deterministic 1M+ seeding, and benchmarks."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict

from sql_ledger_warehouse.benchmark import run_index_benchmarks
from sql_ledger_warehouse.db import connect
from sql_ledger_warehouse.migrator import apply_migrations, get_applied_migrations
from sql_ledger_warehouse.seed import refresh_materialized_views, seed_ledger_entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="slw",
        description="SQL Ledger Warehouse CLI (PostgreSQL 16 migrations, seed, and benchmarks).",
    )
    parser.add_argument("--dsn", default=None, help="PostgreSQL DSN (or SLW_DATABASE_URL).")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="Apply pending SQL migrations idempotently.")

    seed_p = sub.add_parser("seed", help="Populate deterministic synthetic ledger entries.")
    seed_p.add_argument(
        "--entries",
        type=int,
        default=550_000,
        help="Number of balanced journal entries (2 lines each; default 550000 = 1.1M lines).",
    )
    seed_p.add_argument("--batch-size", type=int, default=50_000)

    sub.add_parser("refresh-views", help="Refresh materialized views concurrently.")
    sub.add_parser("benchmark", help="Run EXPLAIN ANALYZE before/after index benchmarks.")

    args = parser.parse_args(argv)

    with connect(args.dsn) as conn:
        if args.command == "migrate":
            newly = apply_migrations(conn)
            all_applied = sorted(get_applied_migrations(conn).keys())
            print(json.dumps({"newly_applied": newly, "applied": all_applied}, indent=2))
            return 0

        if args.command == "seed":
            apply_migrations(conn)
            summary = seed_ledger_entries(
                conn, num_entries=args.entries, batch_size=args.batch_size
            )
            print(json.dumps(asdict(summary), indent=2))
            return 0

        if args.command == "refresh-views":
            refresh_materialized_views(conn)
            print(json.dumps({"refreshed": True}, indent=2))
            return 0

        if args.command == "benchmark":
            report = run_index_benchmarks(conn)
            print(json.dumps(report, indent=2))
            return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
