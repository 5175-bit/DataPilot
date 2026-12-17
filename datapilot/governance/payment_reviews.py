"""Order-level bad-review rates by payment method."""
from scipy.stats import fisher_exact

from ..db import execute_readonly_sql, is_transient_query_error
from .sql_guard import validate_and_rewrite_sql


def payment_bad_review_rates(engine, mode: str) -> dict:
    # Deduplicate the two sources independently. At least one 1–2 star review makes
    # an order a bad-review order. Membership is defined separately for each method.
    sql = """
        WITH rated AS (
            SELECT order_id, MAX(CASE WHEN review_score IN (1, 2) THEN 1 ELSE 0 END) AS bad
            FROM order_reviews WHERE review_score BETWEEN 1 AND 5 GROUP BY order_id
        ), membership AS (
            SELECT DISTINCT order_id, payment_type
            FROM order_payments WHERE payment_type IS NOT NULL AND TRIM(payment_type) <> ''
        ), eligible AS (
            SELECT r.order_id, r.bad FROM rated r
            WHERE EXISTS (SELECT 1 FROM membership m WHERE m.order_id = r.order_id)
        ), totals AS (
            SELECT COUNT(*) AS total, SUM(bad) AS total_bad FROM eligible
        )
        SELECT m.payment_type, COUNT(*) AS used, SUM(e.bad) AS used_bad, t.total, t.total_bad
        FROM eligible e JOIN membership m ON m.order_id = e.order_id CROSS JOIN totals t
        GROUP BY m.payment_type, t.total, t.total_bad ORDER BY m.payment_type
    """
    query = validate_and_rewrite_sql(sql, max_rows=101)
    if not query.allowed:
        return {"ok": False, "error": query.reason}
    try:
        counts = execute_readonly_sql(engine, query.safe_sql)
    except Exception as exc:
        return {"ok": False, "error": "支付方式差评率查询失败。", "retryable": is_transient_query_error(exc)}
    if not counts or len(counts) > 100:
        return {"ok": False, "error": "可用支付分组为空，或超过 100 组。"}

    comparisons = []
    for row in counts:
        used, bad = int(row["used"]), int(row["used_bad"])
        other, bad_other = int(row["total"]) - used, int(row["total_bad"]) - bad
        rate = bad / used
        other_rate = bad_other / other if other else None
        result = {
            "payment_type": row["payment_type"],
            "used_n": used, "used_bad": bad, "used_rate": rate,
            "not_used_n": other, "not_used_bad": bad_other, "not_used_rate": other_rate,
            "difference_pp": round(100 * (rate - other_rate), 4) if other else None,
        }
        if mode == "test":
            result["p_value"] = (
                float(fisher_exact([[bad, used - bad], [bad_other, other - bad_other]]).pvalue) if other else None
            )
            result["p_adjusted"] = None
        comparisons.append(result)

    tested = sorted((r for r in comparisons if r.get("p_value") is not None), key=lambda r: r["p_value"])
    # Holm controls the family-wise error rate even when method comparisons overlap.
    floor = 0.0
    for i, row in enumerate(tested):
        floor = min(1.0, max(floor, (len(tested) - i) * row["p_value"]))
        row["p_adjusted"] = floor
    if mode == "test" and not tested:
        return {"ok": False, "error": "样本只有一种支付方式，缺少未使用该方式的对照订单。",
                "comparisons": comparisons, "safe_sql": query.safe_sql}
    return {"ok": True, "mode": mode, "n": int(counts[0]["total"]), "comparisons": comparisons,
            "test": "two-sided Fisher exact with Holm adjustment" if mode == "test" else "descriptive",
            "definition": "已评价且有支付记录的订单去重；任一评价为 1 或 2 星即记为差评。",
            "grouping": "每次比较使用该方式与未使用该方式的订单，组间互斥。组合支付可参与不同方式的比较。",
            "safe_sql": query.safe_sql}
