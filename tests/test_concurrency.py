"""Concurrency tests against real PostgreSQL 16: SKIP LOCKED, SERIALIZABLE, and Deadlock."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import psycopg


def test_select_for_update_skip_locked_claims_each_row_exactly_once(test_dsn: str) -> None:
    # Prepare 40 fresh PENDING rows in settlement_queue
    with psycopg.connect(test_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM settlement_queue")
            cur.execute(
                """
                INSERT INTO settlement_queue (journal_entry_id, posted_date, status)
                SELECT id, posted_date, 'PENDING'
                FROM journal_entries
                ORDER BY id ASC
                LIMIT 40
                """
            )
        conn.commit()

    def worker(worker_id: int) -> list[int]:
        claimed: list[int] = []
        with psycopg.connect(test_dsn) as conn:
            while True:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id
                        FROM settlement_queue
                        WHERE status = 'PENDING'
                        ORDER BY created_at, id
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                        """
                    )
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        break
                    item_id = int(row[0])
                    cur.execute(
                        """
                        UPDATE settlement_queue
                           SET status = 'DONE',
                               attempts = attempts + 1,
                               locked_by = %s,
                               updated_at = NOW()
                         WHERE id = %s
                        """,
                        (f"worker-{worker_id}", item_id),
                    )
                conn.commit()
                claimed.append(item_id)
        return claimed

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))

    all_claimed = [item for batch in results for item in batch]
    assert len(all_claimed) == 40
    assert len(set(all_claimed)) == 40


def test_serializable_isolation_detects_write_skew(test_dsn: str) -> None:
    # Create two dedicated rows to exercise SSI (Serializable Snapshot Isolation)
    with psycopg.connect(test_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ssi_demo (
                    id INT PRIMARY KEY,
                    active BOOLEAN NOT NULL
                )
                """
            )
            cur.execute("DELETE FROM ssi_demo")
            cur.execute("INSERT INTO ssi_demo VALUES (1, TRUE), (2, TRUE)")
        conn.commit()

    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def tx_worker(target_id: int) -> None:
        with psycopg.connect(test_dsn) as conn:
            conn.isolation_level = psycopg.IsolationLevel.SERIALIZABLE
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) FROM ssi_demo WHERE active = TRUE")
                    row = cur.fetchone()
                    assert row is not None
                    active_count = int(row[0])
                    barrier.wait(timeout=5)
                    if active_count >= 2:
                        cur.execute(
                            "UPDATE ssi_demo SET active = FALSE WHERE id = %s",
                            (target_id,),
                        )
                conn.commit()
            except psycopg.errors.SerializationFailure as exc:
                conn.rollback()
                errors.append(exc)

    t1 = threading.Thread(target=tx_worker, args=(1,))
    t2 = threading.Thread(target=tx_worker, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    # Exactly one transaction must fail with 40001 SerializationFailure
    assert len(errors) == 1
    assert isinstance(errors[0], psycopg.errors.SerializationFailure)


def test_deadlock_detected_on_inverted_lock_order(test_dsn: str) -> None:
    with psycopg.connect(test_dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM accounts WHERE code IN ('1.1.01', '1.1.02') ORDER BY id")
        ids = [int(r[0]) for r in cur.fetchall()]
    assert len(ids) == 2
    first_id, second_id = ids[0], ids[1]

    barrier = threading.Barrier(2)
    deadlocks: list[Exception] = []

    def lock_in_order(a: int, b: int) -> None:
        with psycopg.connect(test_dsn) as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("SET lock_timeout = '5s'")
                    cur.execute("SELECT id FROM accounts WHERE id = %s FOR UPDATE", (a,))
                    barrier.wait(timeout=5)
                    cur.execute("SELECT id FROM accounts WHERE id = %s FOR UPDATE", (b,))
                conn.commit()
            except psycopg.errors.DeadlockDetected as exc:
                conn.rollback()
                deadlocks.append(exc)

    t1 = threading.Thread(target=lock_in_order, args=(first_id, second_id))
    t2 = threading.Thread(target=lock_in_order, args=(second_id, first_id))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(deadlocks) == 1
    assert isinstance(deadlocks[0], psycopg.errors.DeadlockDetected)
