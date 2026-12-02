"""Checksum-verified, idempotent SQL migration runner for PostgreSQL."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

from sql_ledger_warehouse.db import MIGRATIONS_DIR


class MigrationChecksumError(RuntimeError):
    """Raised when an already-applied migration file has been modified."""


@dataclass(frozen=True, slots=True)
class AppliedMigration:
    """Record stored in schema_migrations."""

    version: str
    checksum: str


def _compute_checksum(path: Path) -> str:
    # Normalize CRLF/LF so checksums match identically across Windows and Linux CI
    normalized = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def ensure_migrations_table(conn: psycopg.Connection[Any]) -> None:
    """Create schema_migrations tracking table if it does not exist."""
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version VARCHAR(64) PRIMARY KEY,
                checksum_sha256 CHAR(64) NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    conn.commit()


def get_applied_migrations(conn: psycopg.Connection[Any]) -> dict[str, str]:
    """Return mapping of applied migration version -> checksum_sha256."""
    ensure_migrations_table(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT version, checksum_sha256 FROM schema_migrations ORDER BY version ASC")
        rows = cur.fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


def apply_migrations(
    conn: psycopg.Connection[Any],
    *,
    migrations_dir: Path = MIGRATIONS_DIR,
    max_version: str | None = None,
) -> list[str]:
    """Apply pending SQL migrations in lexical order and return newly applied versions."""
    applied = get_applied_migrations(conn)
    files = sorted(migrations_dir.glob("*.sql"))
    newly_applied: list[str] = []

    for sql_file in files:
        version = sql_file.stem
        if max_version is not None and version > max_version:
            continue

        checksum = _compute_checksum(sql_file)
        if version in applied:
            if applied[version] != checksum:
                raise MigrationChecksumError(
                    f"Checksum mismatch for applied migration {version}: "
                    f"expected {applied[version]}, got {checksum}."
                )
            continue

        sql_text = sql_file.read_text(encoding="utf-8")
        try:
            with conn.cursor() as cur:
                cur.execute(sql_text)
                cur.execute(
                    "INSERT INTO schema_migrations (version, checksum_sha256) VALUES (%s, %s)",
                    (version, checksum),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

        newly_applied.append(version)

    return newly_applied
