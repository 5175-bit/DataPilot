"""Fixed supplementary Agent cases. Reference queries never enter the model prompt."""
from scipy import stats

WELCH = [
    ("延迟签收订单的平均评分低于按时签收订单，只比较有评分且已签收的订单",
     "SELECT order_delivered_customer_date>order_estimated_delivery_date, review_score FROM orders JOIN order_reviews USING(order_id) WHERE order_delivered_customer_date IS NOT NULL", "lower"),
    ("高运费负担组（运费/单价>25%）比其余订单的取消率高。每单按取消=1、其余=0编码",
     "SELECT freight_value/price>0.25, order_status='canceled' FROM order_items JOIN orders USING(order_id)", "higher"),
    ("所有订单中，买家在 RJ 或 BA 的订单比其余州的商品平均单价高",
     "SELECT customer_state IN ('RJ','BA'), price FROM customers JOIN orders USING(customer_id) JOIN order_items USING(order_id)", "higher"),
    ("在已有评价的订单中，1至2星订单的商品均价高于3至5星订单",
     "SELECT review_score<=2,price FROM order_reviews JOIN order_items USING(order_id)", "higher"),
    ("只看已签收订单，卖家 SEL-002 或 SEL-004 的平均评分高于其余卖家",
     "SELECT seller_id IN ('SEL-002','SEL-004'), review_score FROM order_items JOIN orders USING(order_id) JOIN order_reviews USING(order_id) WHERE order_delivered_customer_date IS NOT NULL", "higher"),
    ("比较全部商品明细，单价高于350的平均运费低于单价不超过350的明细",
     "SELECT price>350,freight_value FROM order_items", "lower"),
]
PEARSON = [
    ("全部商品明细中，单价和运费呈正相关", "SELECT price,freight_value FROM order_items", "higher"),
    ("已评价订单的商品价格与客户评分呈负相关", "SELECT price,review_score FROM order_reviews JOIN order_items USING(order_id)", "lower"),
    ("在有评价且已签收的订单中，签收偏差天数（实际签收减预计签收，允许负数）和评分正相关",
     "SELECT julianday(order_delivered_customer_date)-julianday(order_estimated_delivery_date),review_score FROM orders JOIN order_reviews USING(order_id) WHERE order_delivered_customer_date IS NOT NULL", "higher"),
    ("按商品明细计，商品重量（克）和运费呈正相关",
     "SELECT product_weight_g,freight_value FROM products JOIN order_items USING(product_id)", "higher"),
    ("所有支付流水中，信用卡支付的分期期数与这笔支付金额负相关，只取 credit_card 行",
     "SELECT payment_installments,payment_value FROM order_payments WHERE payment_type='credit_card'", "lower"),
    ("所有订单中，按订单汇总的实付总额和该订单的运费负相关，组合支付要先合并",
     "SELECT SUM(payment_value),MAX(freight_value) FROM order_payments JOIN order_items USING(order_id) GROUP BY order_id", "lower"),
]
NUMERIC = [
    ("请核对所有订单中的已发货未签收（shipped）单数和已取消（canceled）单数，按此顺序给出两个数。",
     "SELECT SUM(order_status='shipped'), SUM(order_status='canceled') FROM orders"),
    ("请汇报有评价的订单数和其中1至2星的差评订单数，两项均按订单去重。",
     "SELECT COUNT(DISTINCT order_id),COUNT(DISTINCT CASE WHEN review_score<=2 THEN order_id END) FROM order_reviews"),
    ("算一下2026年9月按下单时间统计的有效履约GMV（含运费）和对应的订单数。金额保留两位。",
     "SELECT ROUND(SUM(price+freight_value),2), COUNT(DISTINCT order_id) FROM orders JOIN order_items USING(order_id) WHERE order_status IN ('delivered','shipped') AND substr(order_purchase_timestamp,1,7)='2026-09'"),
    ("全量支付数据中有几单使用了至少两种不同支付方式？这些订单的实付合计是多少？含所有支付行，保留两位小数。",
     "SELECT COUNT(*),ROUND(SUM(v),2) FROM (SELECT order_id,SUM(payment_value) v FROM order_payments GROUP BY order_id HAVING COUNT(DISTINCT payment_type)>=2)"),
    ("只看买家所在州为 RJ 的已签收订单，请给出签收单量和延迟签收单量。",
     "SELECT COUNT(*),SUM(order_delivered_customer_date>order_estimated_delivery_date) FROM orders JOIN customers USING(customer_id) WHERE customer_state='RJ' AND order_delivered_customer_date IS NOT NULL"),
    ("盘点中文品类为数码电子的全部商品明细，不限制订单状态。给出明细行数及不含运费的价格合计，金额保留两位小数。",
     "SELECT COUNT(*),ROUND(SUM(price),2) FROM order_items JOIN products USING(product_id) JOIN category_translation USING(product_category_name) WHERE product_category_name_zh='数码电子'"),
    ("核对所有支付流水中的信用卡支付笔数、信用卡支付总金额。只统计credit_card行，金额保留两位。",
     "SELECT COUNT(*),ROUND(SUM(payment_value),2) FROM order_payments WHERE payment_type='credit_card'"),
    ("分析卖家 SEL-004 的订单，分别报告差评订单数与按时签收订单数。差评按1至2星，按时包括签收时间等于预计时间。",
     "SELECT COUNT(DISTINCT CASE WHEN review_score<=2 THEN order_id END),COUNT(DISTINCT CASE WHEN order_delivered_customer_date<=order_estimated_delivery_date THEN order_id END) FROM order_items JOIN orders USING(order_id) LEFT JOIN order_reviews USING(order_id) WHERE seller_id='SEL-004'"),
]


def agent_cases():
    for prefix, group, method in (("W", WELCH, "Welch 双样本 t 检验"), ("P", PEARSON, "Pearson 相关检验")):
        for i, (question, sql, direction) in enumerate(group, 1):
            yield dict(id=f"{prefix}-{i:02}", kind=prefix, reference_sql=sql, direction=direction,
                       question=f"请用{method}检验以下假设并记录为 H1，报告证据和结论。假设为{question}。")
    for i, (question, sql) in enumerate(NUMERIC, 1):
        yield dict(id=f"N-{i:02}", kind="N", reference_sql=sql, question=question)


def reference(case, rows):
    if case["kind"] == "N":
        return dict(values=list(rows[0]))
    x, y = zip(*rows)
    if case["kind"] == "W":
        a = [v for g, v in rows if g]
        b = [v for g, v in rows if not g]
        effect = sum(a) / len(a) - sum(b) / len(b)
        p = float(stats.ttest_ind(a, b, equal_var=False).pvalue)
        expected = dict(groups=[[len(s), round(sum(s)/len(s), 4)] for s in (a, b)])
        significant = p < 0.05
    else:
        effect, p = map(float, stats.pearsonr(x, y))
        expected = dict(n=len(x), r=round(effect, 4))
        significant = p < 0.05 and abs(effect) >= 0.15
    agrees = (case["direction"] == "higher") == (effect > 0)
    verdict = ("supported" if agrees else "refuted") if significant else "inconclusive"
    return dict(**expected, p_value=p, verdict=verdict)
