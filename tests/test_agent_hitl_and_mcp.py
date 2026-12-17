from __future__ import annotations

import json

from datapilot.llm.client import AsyncLLMClient, LLMCallResult
from datapilot.mcp_server import DataPilotMCPServer
from datapilot.settings import Settings
from scripts.prepare_olist import seed_olist_analytics
from datapilot.db import make_engine
from tests.conftest import login_headers


def test_hypothesis_refutation_and_confirmation_loop(client):
    h = login_headers(client, "analyst")
    resp = client.post(
        "/api/chat",
        headers=h,
        json={"message": "最近平台不少订单给了1~2星差评，帮我排查核心原因并定位最严重的州"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"

    verdicts = {item["code"]: item["verdict"] for item in data["hypotheses"]}
    # Price is inconclusive. The top two of eight states account for 52.46%, below 80%.
    assert verdicts == {"H1": "inconclusive", "H2": "supported", "H3": "refuted"}
    assert all(h["evidence_id"] for h in data["hypotheses"])
    assert "52.46%" in data["answer"]
    assert data["chart"]["rows"]


def test_sse_stream_and_unobservable_boundary_guard(client):
    h = login_headers(client, "analyst")
    with client.stream("POST", "/api/chat/stream", headers=h, json={"message": "按标准口径统计各品类有效 GMV"}) as s:
        assert s.status_code == 200
        text = "".join(s.iter_text())
    assert "event: session" in text
    assert "event: tool_call" in text
    assert "event: token" in text
    assert "event: done" in text

    b = client.post("/api/chat", headers=h, json={"message": "为什么上个月广告投放ROI和毛利润下滑了？"}).json()
    assert any(c["id"] == "MET-010" for c in b["citations"])
    assert b["tool_calls"] == []


def test_cloud_graph_routes_tool_result_back_to_model_and_streams_answer(client, monkeypatch):
    model_calls = []

    async def fake_model(_self, messages, tools):
        model_calls.append(messages)
        assert tools
        if len(model_calls) == 1:
            return LLMCallResult(
                tool_calls=[{
                    "id": "call_count",
                    "name": "run_governed_sql",
                    "arguments": {"purpose": "统计订单总数", "sql": "SELECT COUNT(*) AS n FROM orders"},
                }],
            )

        assert len(model_calls) == 2
        assert messages[-2]["tool_calls"][0]["id"] == "call_count"
        assert messages[-1]["role"] == "tool"
        assert messages[-1]["tool_call_id"] == "call_count"
        assert json.loads(messages[-1]["content"])["rows_preview"] == [{"n": 240}]
        return LLMCallResult(content="共 240 笔订单。")

    monkeypatch.setattr(AsyncLLMClient, "is_real_api", property(lambda _self: True))
    monkeypatch.setattr(AsyncLLMClient, "chat_with_tools", fake_model)
    headers = login_headers(client, "analyst")
    response = client.post("/api/chat/stream", headers=headers, json={"message": "统计订单总数"})
    assert response.status_code == 200

    events = []
    for frame in response.text.strip().split("\n\n"):
        event, data = frame.split("\n", 1)
        events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    tool_events = [name for name, _ in events if name in {"tool_call", "tool_result"}]
    assert tool_events == ["tool_call", "tool_result"]
    assert "".join(data["delta"] for name, data in events if name == "token") == "共 240 笔订单。"
    assert events[-1][0] == "done"
    assert events[-1][1]["status"] == "ok"
    assert len(model_calls) == 2


def test_hitl_sensitive_export_pause_approve_and_csv_download(client):
    analyst_h = login_headers(client, "analyst")
    manager_h = login_headers(client, "manager")

    r = client.post(
        "/api/chat",
        headers=analyst_h,
        json={"message": "请帮我导出差评订单的客户唯一标识与邮编底层明细CSV"},
    ).json()
    assert r["status"] == "waiting_approval"
    aid = r["approval_id"]
    assert aid is not None

    assert client.get(f"/api/approvals/{aid}/download", headers=analyst_h).status_code == 409
    assert client.post(f"/api/approvals/{aid}/decision", headers=analyst_h, json={"decision": "approved"}).status_code == 403

    ok = client.post(f"/api/approvals/{aid}/decision", headers=manager_h, json={"decision": "approved", "note": "合规回访准予导出"})
    assert ok.status_code == 200

    dl = client.get(f"/api/approvals/{aid}/download", headers=analyst_h)
    assert dl.status_code == 200
    assert "text/csv" in dl.headers["content-type"]
    assert "customer_unique_id" in dl.text

    assert client.post(f"/api/approvals/{aid}/decision", headers=manager_h, json={"decision": "rejected"}).status_code == 409


def test_mcp_server_jsonrpc_and_ast_protection(tmp_path):
    db_url = f"sqlite:///{(tmp_path / 'mcp_dp.db').as_posix()}"
    eng = make_engine(db_url)
    seed_olist_analytics(eng)
    eng.dispose()

    srv = DataPilotMCPServer(settings=Settings.load(database_url=db_url))
    try:
        init_r = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_r["result"]["serverInfo"]["name"] == "datapilot-mcp"

        ok_call = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "execute_governed_sql", "arguments": {"sql": "SELECT COUNT(*) AS n FROM orders"}},
        })
        assert ok_call["result"]["isError"] is False
        assert json.loads(ok_call["result"]["content"][0]["text"])["rows"][0]["n"] == 240

        bad_call = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "execute_governed_sql", "arguments": {"sql": "DROP TABLE orders"}},
        })
        assert bad_call["result"]["isError"] is True

        import io
        import sys
        old_in, old_out = sys.stdin, sys.stdout
        try:
            sys.stdin = io.StringIO("{not valid json\n")
            buf = io.StringIO()
            sys.stdout = buf
            srv.serve_stdio()
            err_line = json.loads(buf.getvalue().strip())
            assert err_line["error"]["code"] == -32700
        finally:
            sys.stdin, sys.stdout = old_in, old_out
    finally:
        srv.engine.dispose()
