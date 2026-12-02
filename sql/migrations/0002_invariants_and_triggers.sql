-- 0002_invariants_and_triggers.sql
-- Database-enforced double-entry invariants, posting-account guards, immutability, and audit triggers.

-- 1. Enforce posting only to leaf/posting accounts (not summary/parent nodes) and matching currency
CREATE OR REPLACE FUNCTION fn_validate_ledger_line_account()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_is_posting BOOLEAN;
    v_currency   CHAR(3);
    v_status     VARCHAR(16);
BEGIN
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

DROP TRIGGER IF EXISTS trg_validate_ledger_line_account ON ledger_lines;
CREATE TRIGGER trg_validate_ledger_line_account
    BEFORE INSERT ON ledger_lines
    FOR EACH ROW
    EXECUTE FUNCTION fn_validate_ledger_line_account();

-- 2. Immutability guard: posted ledger lines cannot have financial fields mutated or be deleted;
--    only reconciliation status (reconciled / reconciled_at) may be updated.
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
        IF NEW.journal_entry_id <> OLD.journal_entry_id
           OR NEW.posted_date <> OLD.posted_date
           OR NEW.account_id <> OLD.account_id
           OR NEW.side <> OLD.side
           OR NEW.amount_cents <> OLD.amount_cents
           OR NEW.currency <> OLD.currency THEN
            RAISE EXCEPTION 'Financial fields of ledger_lines are immutable (id=%); only reconciliation status may be updated',
                OLD.id
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;

    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_prevent_posted_line_mutation ON ledger_lines;
CREATE TRIGGER trg_prevent_posted_line_mutation
    BEFORE UPDATE OR DELETE ON ledger_lines
    FOR EACH ROW
    EXECUTE FUNCTION fn_prevent_posted_line_mutation();

-- 3. Deferred constraint triggers enforcing double-entry balance (SUM(DEBIT) = SUM(CREDIT)) at COMMIT
CREATE OR REPLACE FUNCTION fn_assert_journal_entry_balanced(
    p_entry_id    BIGINT,
    p_posted_date DATE
)
RETURNS VOID
LANGUAGE plpgsql
AS $$
DECLARE
    v_line_count     BIGINT;
    v_debit_sum      BIGINT;
    v_credit_sum     BIGINT;
    v_currency_count BIGINT;
BEGIN
    SELECT
        COUNT(*),
        COALESCE(SUM(CASE WHEN side = 'DEBIT' THEN amount_cents ELSE 0 END), 0),
        COALESCE(SUM(CASE WHEN side = 'CREDIT' THEN amount_cents ELSE 0 END), 0),
        COUNT(DISTINCT currency)
      INTO v_line_count, v_debit_sum, v_credit_sum, v_currency_count
      FROM ledger_lines
     WHERE journal_entry_id = p_entry_id
       AND posted_date = p_posted_date;

    IF v_line_count < 2 THEN
        RAISE EXCEPTION 'Double-entry invariant violated for journal_entry (%, %): requires at least 2 lines, found %',
            p_entry_id, p_posted_date, v_line_count
            USING ERRCODE = '23514';
    END IF;

    IF v_currency_count <> 1 THEN
        RAISE EXCEPTION 'Double-entry invariant violated for journal_entry (%, %): mixed currencies (%) in a single entry',
            p_entry_id, p_posted_date, v_currency_count
            USING ERRCODE = '23514';
    END IF;

    IF v_debit_sum <> v_credit_sum THEN
        RAISE EXCEPTION 'Double-entry invariant violated for journal_entry (%, %): debits (%) <> credits (%)',
            p_entry_id, p_posted_date, v_debit_sum, v_credit_sum
            USING ERRCODE = '23514';
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION fn_enforce_journal_entry_balance()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    PERFORM fn_assert_journal_entry_balanced(NEW.id, NEW.posted_date);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION fn_enforce_double_entry_balance()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM fn_assert_journal_entry_balanced(OLD.journal_entry_id, OLD.posted_date);
    ELSE
        PERFORM fn_assert_journal_entry_balanced(NEW.journal_entry_id, NEW.posted_date);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_enforce_entry_has_balanced_lines ON journal_entries;
CREATE CONSTRAINT TRIGGER trg_enforce_entry_has_balanced_lines
    AFTER INSERT ON journal_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION fn_enforce_journal_entry_balance();

DROP TRIGGER IF EXISTS trg_enforce_double_entry_balance ON ledger_lines;
CREATE CONSTRAINT TRIGGER trg_enforce_double_entry_balance
    AFTER INSERT OR UPDATE OR DELETE ON ledger_lines
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION fn_enforce_double_entry_balance();

-- 4. Audit trail trigger for sensitive master tables (accounts, fee_schedules, journal_entries)
CREATE OR REPLACE FUNCTION fn_audit_row_change()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_pk TEXT;
BEGIN
    IF TG_OP = 'INSERT' THEN
        v_pk := COALESCE(to_jsonb(NEW)->>'id', 'unknown');
        INSERT INTO audit_log (table_name, operation, record_pk, old_data, new_data)
        VALUES (TG_TABLE_NAME, TG_OP, v_pk, NULL, to_jsonb(NEW));
        RETURN NEW;
    ELSIF TG_OP = 'UPDATE' THEN
        v_pk := COALESCE(to_jsonb(NEW)->>'id', 'unknown');
        INSERT INTO audit_log (table_name, operation, record_pk, old_data, new_data)
        VALUES (TG_TABLE_NAME, TG_OP, v_pk, to_jsonb(OLD), to_jsonb(NEW));
        RETURN NEW;
    ELSIF TG_OP = 'DELETE' THEN
        v_pk := COALESCE(to_jsonb(OLD)->>'id', 'unknown');
        INSERT INTO audit_log (table_name, operation, record_pk, old_data, new_data)
        VALUES (TG_TABLE_NAME, TG_OP, v_pk, to_jsonb(OLD), NULL);
        RETURN OLD;
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_audit_accounts ON accounts;
CREATE TRIGGER trg_audit_accounts
    AFTER INSERT OR UPDATE OR DELETE ON accounts
    FOR EACH ROW
    EXECUTE FUNCTION fn_audit_row_change();

DROP TRIGGER IF EXISTS trg_audit_fee_schedules ON fee_schedules;
CREATE TRIGGER trg_audit_fee_schedules
    AFTER INSERT OR UPDATE OR DELETE ON fee_schedules
    FOR EACH ROW
    EXECUTE FUNCTION fn_audit_row_change();
