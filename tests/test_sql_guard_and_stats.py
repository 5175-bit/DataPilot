from __future__ import annotations

from datapilot.governance.sql_guard import validate_and_rewrite_sql
from datapilot.governance.stats_sandbox import pareto_breakdown, pearson_correlation, welch_ttest


def test_sql_ast_guard_blocks_destructive_multi_and_pii():
    ok = validate_and_rewrite_sql("SELECT order_status, COUNT(*) AS c FROM orders GROUP BY order_status", max_rows=100)
    assert ok.allowed is True
    assert "LIMIT 100" in ok.safe_sql.upper()

    assert validate_and_rewrite_sql("DROP TABLE orders").allowed is False
    assert validate_and_rewrite_sql("SELECT 1 FROM orders; DELETE FROM orders").allowed is False
    assert validate_and_rewrite_sql("SELECT username, password_hash FROM users").allowed is False
    assert validate_and_rewrite_sql("SELECT customer_unique_id FROM customers").allowed is False
    assert validate_and_rewrite_sql("SELECT * FROM customers").allowed is False

    agg_ok = validate_and_rewrite_sql("SELECT COUNT(DISTINCT customer_unique_id) AS uv FROM customers")
    assert agg_ok.allowed is True
    cnt_star_ok = validate_and_rewrite_sql("SELECT COUNT(*) AS n FROM customers")
    assert cnt_star_ok.allowed is True

    assert validate_and_rewrite_sql(
        "SELECT customer_unique_id FROM customers UNION SELECT customer_unique_id FROM customers"
    ).allowed is False
    assert validate_and_rewrite_sql("SELECT c.* FROM customers AS c").allowed is False
    assert validate_and_rewrite_sql("SELECT GROUP_CONCAT(customer_unique_id) FROM customers").allowed is False
    assert validate_and_rewrite_sql("SELECT MIN(customer_unique_id) FROM customers").allowed is False

    union_ok = validate_and_rewrite_sql(
        "SELECT order_id FROM orders UNION SELECT order_id FROM order_reviews",
        max_rows=50,
    )
    assert union_ok.allowed is True
    assert "LIMIT 50" in union_ok.safe_sql.upper()


def test_stats_sandbox_welch_correlation_and_pareto():
    res_t = welch_ttest([1, 2, 1, 2, 2, 1, 2], [5, 4, 5, 5, 4, 5, 4], "延迟", "按时")
    assert res_t["ok"] is True
    assert res_t["significant"] is True
    assert res_t["p_value"] < 0.001
    assert res_t["mean_diff"] < -2.0

    res_corr = pearson_correlation([10, 20, 30, 40, 50, 60], [5, 2, 5, 1, 4, 3], "price", "score")
    assert res_corr["ok"] is True
    assert res_corr["significant"] is False

    res_p = pareto_breakdown(
        [{"st": "RJ", "cnt": 50}, {"st": "BA", "cnt": 30}, {"st": "SP", "cnt": 10}, {"st": "MG", "cnt": 10}],
        "st",
        "cnt",
    )
    assert res_p["ok"] is True
    assert res_p["items"][0]["share_pct"] == 50.0
    assert res_p["top3_concentration_pct"] == 90.0
