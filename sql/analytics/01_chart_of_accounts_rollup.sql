-- 01_chart_of_accounts_rollup.sql
-- Hierarchical Trial Balance: rolls up leaf posting account balances to every ancestor node
-- using the recursive view v_chart_of_accounts_hierarchy and mv_daily_account_balances.

WITH account_totals AS (
    SELECT
        account_id,
        SUM(debit_cents)  AS debit_cents,
        SUM(credit_cents) AS credit_cents,
        SUM(net_cents)    AS net_cents
    FROM mv_daily_account_balances
    GROUP BY account_id
),
rolled_up AS (
    SELECT
        ancestor.id AS account_id,
        ancestor.code,
        ancestor.name,
        ancestor.account_type,
        ancestor.depth,
        ancestor.is_posting_account,
        COALESCE(SUM(t.debit_cents), 0)  AS total_debit_cents,
        COALESCE(SUM(t.credit_cents), 0) AS total_credit_cents,
        COALESCE(SUM(t.net_cents), 0)    AS total_net_cents
    FROM v_chart_of_accounts_hierarchy ancestor
    LEFT JOIN v_chart_of_accounts_hierarchy descendant
      ON ancestor.id = ANY(descendant.path_ids)
    LEFT JOIN account_totals t
      ON t.account_id = descendant.id
    GROUP BY
        ancestor.id,
        ancestor.code,
        ancestor.name,
        ancestor.account_type,
        ancestor.depth,
        ancestor.is_posting_account
)
SELECT
    code,
    name,
    account_type,
    depth,
    is_posting_account,
    total_debit_cents,
    total_credit_cents,
    total_net_cents
FROM rolled_up
ORDER BY code;
