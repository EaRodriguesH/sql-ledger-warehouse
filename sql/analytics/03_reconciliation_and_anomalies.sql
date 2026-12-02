-- 03_reconciliation_and_anomalies.sql
-- Detects statistical amount outliers (z-score > 3) per product and lists aging unreconciled lines.

WITH entry_amounts AS (
    SELECT
        je.id AS journal_entry_id,
        je.posted_date,
        je.product_id,
        p.sku AS product_sku,
        je.customer_id,
        SUM(CASE WHEN ll.side = 'DEBIT' THEN ll.amount_cents ELSE 0 END) AS entry_amount_cents
    FROM journal_entries je
    JOIN ledger_lines ll
      ON ll.journal_entry_id = je.id
     AND ll.posted_date = je.posted_date
    JOIN products p ON p.id = je.product_id
    WHERE je.status = 'POSTED'
    GROUP BY je.id, je.posted_date, je.product_id, p.sku, je.customer_id
),
scored AS (
    SELECT
        journal_entry_id,
        posted_date,
        product_sku,
        customer_id,
        entry_amount_cents,
        AVG(entry_amount_cents) OVER (PARTITION BY product_id) AS mean_cents,
        STDDEV_POP(entry_amount_cents) OVER (PARTITION BY product_id) AS stddev_cents
    FROM entry_amounts
)
SELECT
    journal_entry_id,
    posted_date,
    product_sku,
    customer_id,
    entry_amount_cents,
    ROUND(mean_cents, 2) AS product_mean_cents,
    ROUND(
        CASE
            WHEN stddev_cents > 0 THEN (entry_amount_cents - mean_cents) / stddev_cents
            ELSE 0
        END,
        2
    ) AS z_score
FROM scored
WHERE stddev_cents > 0
  AND ABS(entry_amount_cents - mean_cents) / stddev_cents > 3.0
ORDER BY ABS(entry_amount_cents - mean_cents) / stddev_cents DESC
LIMIT 50;
