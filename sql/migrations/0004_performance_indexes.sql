-- 0004_performance_indexes.sql
-- Targeted composite, partial, and covering (INCLUDE) indexes for OLTP + analytical workloads.

-- 1. Composite index for account statement & running balance window queries
CREATE INDEX IF NOT EXISTS ix_ledger_lines_account_date_id
    ON ledger_lines (account_id, posted_date, id);

-- 2. Partial index for open reconciliation queue (small subset where reconciled = FALSE)
CREATE INDEX IF NOT EXISTS ix_ledger_lines_unreconciled_date
    ON ledger_lines (posted_date, account_id)
    WHERE NOT reconciled;

-- 3. Covering index (INCLUDE) enabling Index Only Scans for account balance & range aggregations
CREATE INDEX IF NOT EXISTS ix_ledger_lines_account_date_covering
    ON ledger_lines (account_id, posted_date)
    INCLUDE (side, amount_cents, currency);

-- 4. Partial index for SKIP LOCKED settlement workers
CREATE INDEX IF NOT EXISTS ix_settlement_queue_pending
    ON settlement_queue (created_at, id)
    WHERE status = 'PENDING';
