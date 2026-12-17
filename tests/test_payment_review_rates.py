from collections import Counter, defaultdict

import pytest
from scipy.stats import fisher_exact
from sqlalchemy import text

from datapilot.governance.payment_reviews import payment_bad_review_rates


def test_payment_bad_review_rates_matches_order_level_reference(client):
    engine = client.app.state.engine
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO order_payments
            SELECT order_id, 99, payment_type, payment_installments, payment_value
            FROM order_payments WHERE payment_sequential = 1 AND order_id IN
                (SELECT order_id FROM order_reviews LIMIT 10)
        """))
        conn.execute(text("""
            INSERT INTO order_reviews (review_id, order_id, review_score, review_comment_title, review_comment_message)
            SELECT 'extra_review', order_id, 1, '', '' FROM order_reviews WHERE review_score = 5 LIMIT 1
        """))
        reviews = defaultdict(bool)
        for oid, score in conn.execute(text("SELECT order_id, review_score FROM order_reviews")):
            reviews[oid] |= score <= 2
        methods = defaultdict(set)
        for oid, method in conn.execute(text("SELECT order_id, payment_type FROM order_payments")):
            methods[oid].add(method)
    population = methods.keys() & reviews.keys()
    assert any(len(methods[oid]) > 1 for oid in population)
    raw = payment_bad_review_rates(engine, "describe")
    result = payment_bad_review_rates(engine, "test")
    assert raw["ok"] and result["ok"] and result["n"] == len(population)
    assert len(result["comparisons"]) == len(set.union(*(methods[oid] for oid in population)))
    for row in result["comparisons"]:
        method = row["payment_type"]
        table = Counter((method in methods[oid], reviews[oid]) for oid in population)
        a, b, c, d = [table[x] for x in ((True,True),(True,False),(False,True),(False,False))]
        assert [row["used_n"],row["used_bad"],row["not_used_n"],row["not_used_bad"]] == [a+b,a,c+d,c]
        assert row["used_n"] + row["not_used_n"] == len(population)
        assert row["used_rate"] == pytest.approx(a/(a+b))
        assert row["p_value"] == pytest.approx(fisher_exact([[a,b],[c,d]]).pvalue)
        assert row["p_adjusted"] >= row["p_value"]
        assert row["p_adjusted"] <= 1
    assert all("p_value" not in group for group in raw["comparisons"])
