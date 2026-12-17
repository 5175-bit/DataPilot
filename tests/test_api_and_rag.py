from __future__ import annotations

from tests.conftest import login_headers


def test_auth_schema_and_sql_playground(client):
    assert client.get("/health").status_code == 200
    assert client.get("/api/schema").status_code == 401

    h = login_headers(client, "analyst")
    schema = client.get("/api/schema", headers=h).json()
    assert schema["kpis"]["total_orders"] == 240
    assert len(schema["tables"]) == 9

    ok_sql = client.post(
        "/api/sql/preview",
        headers=h,
        json={"sql": "SELECT order_status, COUNT(*) AS cnt FROM orders GROUP BY order_status", "include_explain": True},
    ).json()
    assert ok_sql["allowed"] is True
    assert ok_sql["row_count"] >= 2
    assert len(ok_sql["explain_plan"]) >= 1

    bad_sql = client.post("/api/sql/preview", headers=h, json={"sql": "DELETE FROM order_reviews"}).json()
    assert bad_sql["allowed"] is False


def test_metric_dictionary_rag_and_domain_filter(client):
    h = login_headers(client, "analyst")
    r = client.get("/api/dictionary/search", params={"q": "标准 GMV 包含取消订单吗", "method": "rerank", "k": 3}, headers=h)
    assert r.status_code == 200
    assert r.json()["hits"][0]["id"] == "MET-001"

    r_gov = client.get(
        "/api/dictionary/search",
        params={"q": "广告投放与成本边界", "method": "bm25", "domain": "governance", "k": 3},
        headers=h,
    )
    assert r_gov.status_code == 200
    hits = r_gov.json()["hits"]
    assert all(x["domain"] == "governance" for x in hits)
    assert hits[0]["id"] == "MET-010"
