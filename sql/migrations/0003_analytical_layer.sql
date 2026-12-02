-- 0003_analytical_layer.sql
-- Recursive chart-of-accounts view and concurrently refreshable materialized views.

CREATE OR REPLACE VIEW v_chart_of_accounts_hierarchy AS
WITH RECURSIVE tree AS (
    SELECT
        a.id,
        a.code,
        a.parent_id,
        a.name,
        a.account_type,
        a.currency,
        a.is_posting_account,
        0 AS depth,
        a.code::TEXT AS root_code,
        a.code::TEXT AS path_codes,
        a.name::TEXT AS path_names,
        ARRAY[a.id] AS path_ids
    FROM accounts a
    WHERE a.parent_id IS NULL

    UNION ALL

    SELECT
        child.id,
        child.code,
        child.parent_id,
        child.name,
        child.account_type,
        child.currency,
        child.is_posting_account,
        t.depth + 1 AS depth,
        t.root_code,
        t.path_codes || ' > ' || child.code AS path_codes,
        t.path_names || ' > ' || child.name AS path_names,
        t.path_ids || child.id AS path_ids
    FROM accounts child
    JOIN tree t ON t.id = child.parent_id
    WHERE NOT (child.id = ANY(t.path_ids))
)
SELECT
    id,
    code,
    parent_id,
    name,
    account_type,
    currency,
    is_posting_account,
    depth,
    root_code,
    path_codes,
    path_names,
    path_ids
FROM tree;

-- Materialized view 1: Daily balances per account (supports CONCURRENTLY refresh via unique index)
CREATE MATERIALIZED VIEW IF NOT EXISTS mv_daily_account_balances AS
SELECT
    ll.posted_date,
    ll.account_id,
    a.code AS account_code,
    a.account_type,
    ll.currency,
    COUNT(*) AS line_count,
    SUM(CASE WHEN ll.side = 'DEBIT' THEN ll.amount_cents ELSE 0 END) AS debit_cents,
    SUM(CASE WHEN ll.side = 'CREDIT' THEN ll.amount_cents ELSE 0 END) AS credit_cents,
    SUM(CASE WHEN ll.side = 'DEBIT' THEN ll.amount_cents ELSE -ll.amount_cents END) AS net_cents
FROM ledger_lines ll
JOIN accounts a ON a.id = ll.account_id
GROUP BY ll.posted_date, ll.account_id, a.code, a.account_type, ll.currency
WITH DATA;

CREATE UNIQUE INDEX IF NOT EXISTS uq_mv_daily_account_balances
    ON mv_daily_account_balances (posted_date, account_id, currency);

-- Materialized view 2: Monthly revenue & volume per product and customer segment
CREATE MATERIALIZED VIEW IF NOT EXISTS mv_monthly_product_revenue AS
SELECT
    DATE_TRUNC('month', je.posted_date)::DATE AS month_start,
    je.product_id,
    p.sku AS product_sku,
    p.category AS product_category,
    c.segment AS customer_segment,
    ll.currency,
    COUNT(DISTINCT je.id) AS entry_count,
    SUM(CASE WHEN ll.side = 'CREDIT' THEN ll.amount_cents ELSE 0 END) AS gross_credit_cents
FROM journal_entries je
JOIN ledger_lines ll
  ON ll.journal_entry_id = je.id
 AND ll.posted_date = je.posted_date
JOIN accounts a ON a.id = ll.account_id
JOIN products p ON p.id = je.product_id
JOIN customers c ON c.id = je.customer_id
WHERE a.account_type = 'REVENUE'
  AND je.status = 'POSTED'
GROUP BY
    DATE_TRUNC('month', je.posted_date)::DATE,
    je.product_id,
    p.sku,
    p.category,
    c.segment,
    ll.currency
WITH DATA;

CREATE UNIQUE INDEX IF NOT EXISTS uq_mv_monthly_product_revenue
    ON mv_monthly_product_revenue (month_start, product_id, customer_segment, currency);
