-- 02_running_balance_and_moving_avg.sql
-- Window functions: daily running balance, 7-day moving average, and dense ranking by account.

WITH daily AS (
    SELECT
        posted_date,
        account_id,
        account_code,
        net_cents,
        line_count
    FROM mv_daily_account_balances
)
SELECT
    posted_date,
    account_id,
    account_code,
    net_cents,
    SUM(net_cents) OVER (
        PARTITION BY account_id
        ORDER BY posted_date
        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
    ) AS running_balance_cents,
    ROUND(
        AVG(net_cents) OVER (
            PARTITION BY account_id
            ORDER BY posted_date
            ROWS BETWEEN 6 PRECEDING AND CURRENT ROW
        ),
        2
    ) AS moving_avg_7d_cents,
    DENSE_RANK() OVER (
        PARTITION BY posted_date
        ORDER BY ABS(net_cents) DESC
    ) AS daily_activity_rank
FROM daily
ORDER BY account_id, posted_date;
