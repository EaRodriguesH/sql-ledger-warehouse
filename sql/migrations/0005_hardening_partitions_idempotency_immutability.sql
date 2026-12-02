-- 0005_hardening_partitions_idempotency_immutability.sql
-- Hardens global idempotency across partitions, extends monthly partitions through 2028-12
-- via a reusable maintenance function, and closes immutability gaps (id, created_at,
-- unreconciliation, TRUNCATE, and inserts into REVERSED journal entries).

-- 1. Global idempotency key registry across all posted_date partitions (M1)
CREATE TABLE IF NOT EXISTS journal_idempotency_keys (
    idempotency_key VARCHAR(128) PRIMARY KEY,
    journal_entry_id BIGINT NOT NULL,
    posted_date DATE NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (journal_entry_id, posted_date)
        REFERENCES journal_entries(id, posted_date) ON DELETE RESTRICT
);

INSERT INTO journal_idempotency_keys (idempotency_key, journal_entry_id, posted_date)
SELECT idempotency_key, id, posted_date
FROM journal_entries
WHERE idempotency_key IS NOT NULL
ON CONFLICT (idempotency_key) DO NOTHING;

CREATE OR REPLACE FUNCTION fn_register_journal_idempotency_key()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.idempotency_key IS NOT NULL THEN
        INSERT INTO journal_idempotency_keys (idempotency_key, journal_entry_id, posted_date)
        VALUES (NEW.idempotency_key, NEW.id, NEW.posted_date);
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_register_journal_idempotency_key ON journal_entries;
CREATE TRIGGER trg_register_journal_idempotency_key
    AFTER INSERT ON journal_entries
    FOR EACH ROW
    EXECUTE FUNCTION fn_register_journal_idempotency_key();

-- 2. Harden ledger_lines immutability and REVERSED entry guard (M3)
CREATE OR REPLACE FUNCTION fn_validate_ledger_line_account()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_is_posting   BOOLEAN;
    v_currency     CHAR(3);
    v_status       VARCHAR(16);
    v_entry_status VARCHAR(16);
BEGIN
    SELECT status
      INTO v_entry_status
      FROM journal_entries
     WHERE id = NEW.journal_entry_id
       AND posted_date = NEW.posted_date;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Journal entry (%, %) does not exist', NEW.journal_entry_id, NEW.posted_date
            USING ERRCODE = '23503';
    END IF;

    IF v_entry_status = 'REVERSED' THEN
        RAISE EXCEPTION 'Cannot post ledger line to REVERSED journal entry (%, %)',
            NEW.journal_entry_id, NEW.posted_date
            USING ERRCODE = '23514';
    END IF;

    SELECT is_posting_account, currency, status
      INTO v_is_posting, v_currency, v_status
      FROM accounts
     WHERE id = NEW.account_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Account % does not exist', NEW.account_id
            USING ERRCODE = '23503';
    END IF;

    IF NOT v_is_posting THEN
        RAISE EXCEPTION 'Cannot post ledger line to synthetic/non-posting account %', NEW.account_id
            USING ERRCODE = '23514';
    END IF;

    IF v_status <> 'ACTIVE' THEN
        RAISE EXCEPTION 'Cannot post ledger line to non-active account % (status=%)', NEW.account_id, v_status
            USING ERRCODE = '23514';
    END IF;

    IF v_currency <> NEW.currency THEN
        RAISE EXCEPTION 'Currency mismatch: account % uses %, line provided %', NEW.account_id, v_currency, NEW.currency
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION fn_prevent_posted_line_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Ledger lines are immutable and cannot be deleted (id=%, posted_date=%); create a reversal entry instead',
            OLD.id, OLD.posted_date
            USING ERRCODE = '23514';
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF NEW.id <> OLD.id
           OR NEW.journal_entry_id <> OLD.journal_entry_id
           OR NEW.posted_date <> OLD.posted_date
           OR NEW.account_id <> OLD.account_id
           OR NEW.side <> OLD.side
           OR NEW.amount_cents <> OLD.amount_cents
           OR NEW.currency <> OLD.currency
           OR NEW.created_at <> OLD.created_at THEN
            RAISE EXCEPTION 'Financial and identity fields of ledger_lines are immutable (id=%); only one-way reconciliation is allowed',
                OLD.id
                USING ERRCODE = '23514';
        END IF;

        IF OLD.reconciled = TRUE
           AND (NEW.reconciled = FALSE OR NEW.reconciled_at IS DISTINCT FROM OLD.reconciled_at) THEN
            RAISE EXCEPTION 'Cannot unreconcile or alter reconciliation timestamp of ledger_line (id=%)',
                OLD.id
                USING ERRCODE = '23514';
        END IF;

        RETURN NEW;
    END IF;

    RETURN NULL;
END;
$$;

-- Block TRUNCATE on parent ledger_lines and on every individual partition
CREATE OR REPLACE FUNCTION fn_prevent_ledger_truncate()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'TRUNCATE is forbidden on immutable ledger table %', TG_TABLE_NAME
        USING ERRCODE = '23514';
END;
$$;

DROP TRIGGER IF EXISTS trg_prevent_ledger_truncate ON ledger_lines;
CREATE TRIGGER trg_prevent_ledger_truncate
    BEFORE TRUNCATE ON ledger_lines
    FOR EACH STATEMENT
    EXECUTE FUNCTION fn_prevent_ledger_truncate();

-- Attach TRUNCATE guard to all existing partitions of ledger_lines
DO $$
DECLARE
    part RECORD;
BEGIN
    FOR part IN
        SELECT c.relname AS part_name
        FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        WHERE i.inhparent = 'ledger_lines'::regclass
    LOOP
        EXECUTE FORMAT(
            'DROP TRIGGER IF EXISTS trg_prevent_ledger_truncate ON %I;
             CREATE TRIGGER trg_prevent_ledger_truncate
                 BEFORE TRUNCATE ON %I
                 FOR EACH STATEMENT
                 EXECUTE FUNCTION fn_prevent_ledger_truncate()',
            part.part_name, part.part_name
        );
    END LOOP;
END
$$;

-- 3. Reusable monthly partition maintenance function + extend partitions through 2028-12 (M2)
CREATE OR REPLACE FUNCTION ensure_monthly_partitions(p_from DATE, p_to DATE)
RETURNS INTEGER
LANGUAGE plpgsql
AS $$
DECLARE
    m_start DATE := DATE_TRUNC('month', p_from)::DATE;
    m_end   DATE;
    suffix  TEXT;
    created INTEGER := 0;
BEGIN
    IF p_to <= p_from THEN
        RAISE EXCEPTION 'p_to (%) must be greater than p_from (%)', p_to, p_from
            USING ERRCODE = '22023';
    END IF;

    WHILE m_start < p_to LOOP
        m_end := (m_start + INTERVAL '1 month')::DATE;
        suffix := TO_CHAR(m_start, 'YYYY_MM');

        IF to_regclass(FORMAT('journal_entries_%s', suffix)) IS NULL THEN
            EXECUTE FORMAT(
                'CREATE TABLE journal_entries_%s PARTITION OF journal_entries
                 FOR VALUES FROM (%L) TO (%L)',
                suffix, m_start, m_end
            );
            created := created + 1;
        END IF;

        IF to_regclass(FORMAT('ledger_lines_%s', suffix)) IS NULL THEN
            EXECUTE FORMAT(
                'CREATE TABLE ledger_lines_%s PARTITION OF ledger_lines
                 FOR VALUES FROM (%L) TO (%L)',
                suffix, m_start, m_end
            );
            EXECUTE FORMAT(
                'CREATE TRIGGER trg_prevent_ledger_truncate
                     BEFORE TRUNCATE ON ledger_lines_%s
                     FOR EACH STATEMENT
                     EXECUTE FUNCTION fn_prevent_ledger_truncate()',
                suffix
            );
            created := created + 1;
        END IF;

        m_start := m_end;
    END LOOP;

    RETURN created;
END;
$$;

SELECT ensure_monthly_partitions(DATE '2027-01-01', DATE '2029-01-01');
