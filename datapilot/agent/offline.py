"""Offline examples select queries locally. Every verdict comes from actual measurements."""
from __future__ import annotations

from .tools import AnalyticsToolbox


def analyze(scenario: str, question: str, toolbox: AnalyticsToolbox, emit) -> dict:
    calls, steps, lines, missing = [], [], [], []

    def run(name, **args):
        meta = {"step": len(calls) + 1, "tool": name}
        emit({"event": "tool_call", "data": {**meta, "arguments": args}})
        result = toolbox.execute(name, args)
        calls.append({**meta, "arguments": args, "result": result})
        steps.append({"node": name, "step": meta["step"], "ok": result["ok"]})
        emit({"event": "tool_result", "data": {**meta, "ok": result["ok"], "result": result}})
        if result.get("hypothesis"):
            emit({"event": "hypothesis", "data": result["hypothesis"]})
        return result

    def record(code, result, direction):
        if not result.get("evidence_id"):
            missing.append(f"{code} 缺少证据。{result.get('error', '查询没有有效样本')}")
            return
        saved = run("record_hypothesis", code=code, evidence_id=result["evidence_id"], direction=direction)
        if not saved["ok"]:
            missing.append(saved["error"])
            return
        card = saved["hypothesis"]
        label = {"supported": "数据支持", "refuted": "方向或占比与假设不符", "inconclusive": "证据不足"}[card["verdict"]]
        lines.append(f"**{code} {card['statement']}（{label}）**\n{card['effect_summary']} [{card['evidence_id']}]")
        return card["verdict"]

    def finish(answer, approval_id=None):
        status = ""
        if missing:
            status = "partial_evidence" if lines else "insufficient_evidence"
            answer += "\n\n" + "\n".join(missing)
        return {"tool_calls": calls, "steps": steps, "final_answer": answer, "error_status": status,
                "interrupted": bool(approval_id), "approval_id": approval_id}

    queries = {"reviews": "差评率 延迟签收率 统计检验", "export": "客户隐私脱敏与敏感明细导出审批",
               "cancellation": "订单取消率 运费负担率 统计显著性"}
    run("search_metric_dictionary", query=queries.get(scenario, question)[:300].ljust(2), k=4)
    if scenario == "export":
        export_sql = (
            "SELECT o.order_id, c.customer_unique_id, c.customer_zip_code_prefix, c.customer_state, "
            "r.review_score, o.order_delivered_customer_date "
            "FROM orders o INNER JOIN customers c ON o.customer_id = c.customer_id "
            "INNER JOIN order_reviews r ON o.order_id = r.order_id "
            "WHERE r.review_score <= 2 ORDER BY o.order_purchase_timestamp DESC LIMIT 100"
        )
        req = run("request_sensitive_export", purpose=("导出申请 " + question)[:400], sql_query=export_sql)
        if req.get("requires_approval"):
            return finish(f"差评客户明细共 {req['row_count']} 行，申请单 {req['approval_id']} 正等待主管审批 [MET-012]。",
                          req["approval_id"])
        missing.append(req["error"])
        return finish("导出未提交。")

    if scenario == "gmv":
        sql_gmv = (
            "SELECT ct.product_category_name_zh AS category, "
            "COUNT(DISTINCT o.order_id) AS order_cnt, "
            "ROUND(SUM(oi.price + oi.freight_value), 2) AS gmv "
            "FROM orders o INNER JOIN order_items oi ON o.order_id = oi.order_id "
            "INNER JOIN products p ON oi.product_id = p.product_id "
            "LEFT JOIN category_translation ct ON p.product_category_name = ct.product_category_name "
            "WHERE o.order_status IN ('delivered', 'shipped') "
            "GROUP BY ct.product_category_name_zh ORDER BY gmv DESC"
        )
        result = run("run_governed_sql", purpose="各品类有效 GMV 与订单数", sql=sql_gmv)
        total = run("run_governed_sql", purpose="有效 GMV 总量", sql=(
            "SELECT ROUND(SUM(oi.price + oi.freight_value), 2) AS gmv FROM orders o "
            "JOIN order_items oi ON o.order_id=oi.order_id WHERE o.order_status IN ('delivered','shipped')"))
        if not total.get("has_evidence") or not result.get("has_evidence"):
            missing.append("未能取得完整的有效订单数据。")
            return finish("无法计算 GMV。")
        rows = result["rows_preview"]
        top = "\n".join(f"- {r['category']} · {r['order_cnt']} 单 · R${r['gmv']:,.2f}" for r in rows[:5])
        return finish(f"### 品类 GMV [MET-001]\n\n有效 GMV 共 R${total['rows_preview'][0]['gmv']:,.2f}。\n\n{top}")

    if scenario == "cancellation":
        result = run("run_welch_ttest", sql=(
            "SELECT CASE WHEN SUM(oi.freight_value) / NULLIF(SUM(oi.price),0) > 0.25 "
            "THEN '高运费' ELSE '常规运费' END AS fg, "
            "CASE WHEN o.order_status='canceled' THEN 1.0 ELSE 0.0 END AS cancel_rate "
            "FROM orders o JOIN order_items oi ON o.order_id=oi.order_id "
            "GROUP BY o.order_id,o.order_status HAVING SUM(oi.price)>0 ORDER BY o.order_id LIMIT 5000"),
            group_col="fg", value_col="cancel_rate", group_a_value="高运费", group_b_value="常规运费")
        record("H1", result, "higher")
        if result.get("ok"):
            lines.append(f"高运费组取消率 {result['group_a']['mean']:.2%}，常规组 {result['group_b']['mean']:.2%}。")
        header = "### 运费负担与取消率 [MET-005] [MET-006]\n按订单汇总运费与商品金额，比例超过 25% 为高运费组。"
    else:
        header = "### 价格、签收与评分 [MET-003] [MET-004]\n按订单比较均价与平均评分，物流分析仅含日期完整的已签收订单。"
        price = run("run_correlation_or_pareto", mode="correlation",
                    sql="SELECT AVG(oi.price) AS item_price, AVG(r.review_score) AS review_score "
                        "FROM order_reviews r JOIN order_items oi ON r.order_id=oi.order_id GROUP BY r.order_id ORDER BY r.order_id LIMIT 5000",
                    col_x="item_price", col_y="review_score")
        record("H1", price, "lower")
        late = run("run_welch_ttest", group_col="delivery_group", value_col="review_score",
                   group_a_value="延迟签收", group_b_value="按时签收", sql=(
                       "SELECT CASE WHEN o.order_delivered_customer_date > o.order_estimated_delivery_date "
                       "THEN '延迟签收' ELSE '按时签收' END AS delivery_group, AVG(r.review_score) AS review_score "
                       "FROM orders o JOIN order_reviews r ON o.order_id=r.order_id WHERE o.order_status='delivered' "
                       "AND o.order_delivered_customer_date IS NOT NULL AND o.order_estimated_delivery_date IS NOT NULL "
                       "GROUP BY o.order_id,o.order_delivered_customer_date,o.order_estimated_delivery_date ORDER BY o.order_id LIMIT 5000"))
        if record("H2", late, "lower") == "supported":
            emit({"event": "thought", "data": {"node": "drill_down", "message": "延迟组评分较低，按州统计延迟差评订单。"}})
            pareto = run("run_correlation_or_pareto", mode="pareto", col_x="state", col_y="late_low_reviews",
                         sql="SELECT c.customer_state AS state, COUNT(DISTINCT o.order_id) AS late_low_reviews "
                             "FROM orders o JOIN customers c ON o.customer_id=c.customer_id "
                             "JOIN order_reviews r ON o.order_id=r.order_id WHERE o.order_status='delivered' "
                             "AND o.order_delivered_customer_date>o.order_estimated_delivery_date "
                             "AND r.review_score<=2 GROUP BY c.customer_state")
            record("H3", pareto, "pareto80")
            if pareto.get("items"):
                lines.append("贡献居前的州 [MET-009]：" + "、".join(
                    f"{v['group']} ({v['share_pct']}%)" for v in pareto["items"][:3]))
    if any((r.get("n", 0) >= 5000 or
            r.get("group_a", {}).get("n", 0) + r.get("group_b", {}).get("n", 0) >= 5000)
           for r in (c["result"] for c in calls)):
        header += "\n检验按订单编号排序，各取前 5000 个符合条件的订单，结果仅描述该样本。"
    return finish("\n\n".join([header, *lines, "以上为观测数据的关联分析，无法单独确定因果或近期变化 [MET-008]。"]))
