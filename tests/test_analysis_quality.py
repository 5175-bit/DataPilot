import json

from sqlalchemy import text
from sqlmodel import Session

from datapilot.agent.graph import resume_export_approval
from datapilot.governance.stats_sandbox import pareto_breakdown, pearson_correlation, welch_ttest
from datapilot.llm.client import AsyncLLMClient, LLMCallResult
from datapilot.models import ExportApproval, User
from tests.conftest import login_headers
from tests.test_parallel_analysis import _sql_task, _tool_call, _stream


def test_constant_inputs_tiny_p_and_uniform_pareto():
    for result in (welch_ttest([2, 2], [2, 2]), pearson_correlation([1]*3, [2, 3, 4])):
        assert result["ok"] is False
        json.dumps(result, allow_nan=False)
    assert 0 < welch_ttest([1, 2]*30, [4, 5]*30)["p_value"] < 1e-10
    p = pareto_breakdown([dict(g=i, n=1) for i in range(100)], "g", "n")
    assert p["groups_to_80"] == 80 and p["top20_share_pct"] == 20
    assert not p["meets_80_20"] and "明显头部" not in p["conclusion"]


def test_reversed_scores_and_missing_dates(client):
    h = login_headers(client, "analyst")
    with client.app.state.engine.begin() as conn:
        conn.execute(text("""UPDATE order_reviews SET review_score=CASE WHEN order_id IN
            (SELECT order_id FROM orders WHERE order_delivered_customer_date > order_estimated_delivery_date)
            THEN 4+(rowid%2) ELSE 1+(rowid%2) END"""))
    r = client.post("/api/chat", headers=h, json={"message": "差评原因"}).json()
    assert {v["code"]: v["verdict"] for v in r["hypotheses"]}["H2"] == "refuted"
    assert "H3" not in r["answer"] and "核心诱因" not in r["answer"]
    with client.app.state.engine.begin() as conn:
        conn.execute(text("UPDATE orders SET order_estimated_delivery_date=NULL"))
    r = client.post("/api/chat/stream", headers=h, json={"message": "差评原因"})
    assert "event: done" in r.text and "partial_evidence" in r.text


def test_missing_evidence_does_not_create_card(client, monkeypatch):
    async def model(self, messages, tools):
        if messages[-1]["role"] == "user":
            return _tool_call("record_hypothesis", {
                "code": "H1", "statement": "价格和评分正相关", "verdict": "supported",
                "effect_summary": "未执行检验", "p_value": 0.002,
            })
        return LLMCallResult(content="证据不足")
    _, events = _stream(client, monkeypatch, model)
    assert not any(k == "hypothesis" for k, _ in events)
    assert not next(v["ok"] for k, v in events if k == "tool_result")


def test_null_metrics_are_not_evidence(client, monkeypatch):
    async def model(self, messages, tools):
        if messages[-1]["role"] == "user":
            tasks = [_sql_task("平均金额", "order_items", "price"), _sql_task("平均运费", "order_items", "freight_value")]
            for task in tasks:
                col = task["arguments"]["sql"].split(" AS ")[1].split()[0]
                task["arguments"]["sql"] = f"SELECT AVG({col}) AS v FROM order_items WHERE price < 0"
            return _tool_call("dispatch_analysis", {"tasks": tasks})
        return LLMCallResult(content="不应展示的数值 100")
    _, events = _stream(client, monkeypatch, model)
    assert events[-1][1]["status"] == "insufficient_evidence"
    assert "100" not in "".join(v["delta"] for k,v in events if k == "token")


def test_model_timeout_not_success(client, monkeypatch):
    async def model(self, messages, tools):
        raise TimeoutError()
    _, events = _stream(client, monkeypatch, model)
    assert events[-1][1]["status"] == "model_error"
    assert next(d for k,d in events if k == "trace")["status"] == "model_error"


def test_two_stale_approval_readers_only_one_wins(client):
    import pytest
    h = login_headers(client, "analyst")
    aid = client.post("/api/chat", headers=h, json={"message":"导出差评明细"}).json()["approval_id"]
    engine = client.app.state.engine
    with Session(engine) as a, Session(engine) as b:
        first, stale = a.get(ExportApproval, aid), b.get(ExportApproval, aid)
        resume_export_approval(a, first, "approved", "", a.get(User, "usr_manager"))
        with pytest.raises(ValueError):
            resume_export_approval(b, stale, "rejected", "", b.get(User, "usr_manager"))
    with Session(engine) as db:
        assert db.get(ExportApproval, aid).status == "approved"


def test_new_branches_then_approval_survives_new_app(client, monkeypatch):
    from datapilot.main import create_app
    from fastapi.testclient import TestClient

    turns = []
    async def model(self, messages, tools):
        turns.append({tool["function"]["name"] for tool in tools})
        if len(turns) == 1:
            return _tool_call("dispatch_analysis", {"tasks": [
                _sql_task("订单数量", "orders", "orders_n"),
                _sql_task("评价数量", "order_reviews", "reviews_n")]})
        if len(turns) == 2:
            return _tool_call("dispatch_analysis", {"tasks": [
                _sql_task("卖家数量", "sellers", "sellers_n"),
                {"title": "价格关联", "tool": "run_correlation_or_pareto",
                 "arguments": {"sql": "SELECT price, freight_value FROM order_items",
                               "mode": "correlation", "col_x": "price", "col_y": "freight_value"}}]})
        if len(turns) == 3:
            return _tool_call("request_sensitive_export", {
                "purpose": "回访研究申请", "sql_query": "SELECT customer_unique_id FROM customers LIMIT 2"})
        if len(turns) == 4:
            observations = [json.loads(m["content"]) for m in messages if m["role"]=="tool"]
            ev = observations[1]["branches"][1]["evidence_id"]
            return _tool_call("record_hypothesis", {"code":"H4","direction":"higher","evidence_id":ev})
        return LLMCallResult(content="审批后继续分析，已记录假设。")

    monkeypatch.setattr(AsyncLLMClient, "is_real_api", property(lambda self: True))
    monkeypatch.setattr(AsyncLLMClient, "chat_with_tools", model)
    h = login_headers(client, "analyst")
    data = client.post("/api/chat", headers=h, json={"message":"分析后申请导出，批准后记录假设"}).json()
    assert data["status"] == "waiting_approval"
    assert len(turns) == 3
    assert "dispatch_analysis" in turns[1] and "request_sensitive_export" in turns[2]
    assert sorted(x["branch_id"] for x in data["tool_calls"] if "branch_id" in x)==["A1","A2","A3","A4"]
    app = create_app(database_url=str(client.app.state.engine.url), auto_seed=False)
    with TestClient(app) as restarted:
        review = restarted.post(f"/api/approvals/{data['approval_id']}/decision",
                                headers=login_headers(restarted,"manager"), json={"decision":"approved"})
        assert review.json()["resume_status"] == "ok", review.text
        assert len(turns) == 5 and "request_sensitive_export" not in turns[3]
        history = restarted.get(f"/api/sessions/{data['session_id']}", headers=h).json()
        assert history["messages"][-1]["content"].startswith("审批后继续分析")
        assert history["hypotheses"][0]["code"] == "H4"
        assert len(restarted.get("/api/approvals",headers=h).json()) == 1
    app.state.engine.dispose()


def test_rejection_resumes_once_without_download(client):
    h = login_headers(client,"analyst")
    r = client.post("/api/chat",headers=h,json={"message":"导出差评明细"}).json()
    path = f"/api/approvals/{r['approval_id']}"
    result = client.post(path+"/decision",headers=login_headers(client,"manager"),json={"decision":"rejected"})
    assert result.json()["resume_status"] == "ok"
    assert client.get(path+"/download",headers=h).status_code == 409
    history = client.get(f"/api/sessions/{r['session_id']}",headers=h).json()
    assert "已驳回" in history["messages"][-1]["content"]


def test_upstream_streams_before_done_and_assembles_tool_fragments(monkeypatch):
    import asyncio
    import httpx
    from dataclasses import replace
    from datapilot.settings import Settings

    emitted = []
    async def run():
        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                for word in ["第一段", "第二段"]:
                    yield ("data: "+json.dumps({"choices":[{"delta":{"content":word}}]})+"\n\n").encode()
                    assert emitted[-1] == word
                yield b'data: {"choices":[],"usage":{"total_tokens":9}}\n\ndata: [DONE]\n\n'
        class Tools(httpx.AsyncByteStream):
            async def __aiter__(self):
                for item in [{"id":"test","index":0,"function":{"name":"inspect_schema","arguments":"{"}},
                             {"index":0,"function":{"arguments":"}"}}]:
                    yield ("data: "+json.dumps({"choices":[{"delta":{"tool_calls":[item]}}]})+"\n\n").encode()
                yield b"data: [DONE]\n\n"
        bodies = iter([Body(), Tools()])
        def handle(request):
            assert json.loads(request.content)["stream"] is True
            return httpx.Response(200,headers={"content-type":"text/event-stream"},stream=next(bodies))
        factory = httpx.AsyncClient
        monkeypatch.setattr(httpx,"AsyncClient",lambda **kwargs: factory(transport=httpx.MockTransport(handle), **kwargs))
        llm = AsyncLLMClient(replace(Settings.load(),llm_mode="api",llm_api_key="test",llm_base_url="https://example.invalid"))
        llm.on_text = emitted.append
        answer = await llm.chat_with_tools([],[])
        assert answer.content == "".join(emitted) and answer.total_tokens == 9
        response = await llm.chat_with_tools([],[])
        assert response.tool_calls == [{"id":"test","name":"inspect_schema","arguments":{}}]
    asyncio.run(run())


def test_summary_failure_and_trace(client, monkeypatch):
    async def model(self, messages, tools):
        if messages[-1]["role"] == "user":
            return _tool_call("dispatch_analysis", {"tasks": [
                _sql_task("订单数量", "orders", "n"),
                _sql_task("评价数量", "order_reviews", "n")]})
        raise TimeoutError()
    h, events = _stream(client, monkeypatch, model)
    assert events[-1][1]["status"] == "summary_error"
    trace = client.get("/api/traces", headers=h).json()[0]
    assert trace["status"] == "summary_error"
    assert {step["branch_id"] for step in trace["steps"] if "branch_id" in step} == {"A1", "A2"}


def test_actual_http_stream_through_graph_and_sse(client, monkeypatch):
    import httpx
    from contextlib import asynccontextmanager
    from dataclasses import replace

    client.app.state.settings = replace(client.app.state.settings, llm_mode="api", llm_api_key="test",
                                        llm_base_url="https://example.invalid")
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for text in ("当前样本", "共有订单"):
                yield ("data: "+json.dumps({"choices":[{"delta":{"content":text}}]})+"\n\n").encode()
            yield b'data: {"choices":[],"usage":{"total_tokens":19}}\n\ndata: [DONE]\n\n'

    @asynccontextmanager
    async def stream(self,method,url,headers,json):
        assert json["stream"] and url.startswith("https://example.invalid")
        yield httpx.Response(200,headers={"content-type":"text/event-stream"},
                             stream=Body(),request=httpx.Request(method,url))
    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    h = login_headers(client,"analyst")
    response = client.post("/api/chat/stream", headers=h, json={"message":"说明样本"})
    tokens = [json.loads(frame.split("data: ")[1])["delta"] for frame in response.text.split("\n\n")
              if frame.startswith("event: token")]
    assert tokens == ["当前样本","共有订单"]
    trace = client.get("/api/traces", headers=h).json()[0]
    assert trace["total_tokens"] == 19
    assert 0 < trace["ttft_ms"] <= trace["latency_ms"]


def test_same_session_cannot_reuse_old_test_as_fresh_evidence(client, monkeypatch):
    h = login_headers(client,"analyst")
    old = client.post("/api/chat",headers=h,json={"message":"差评"}).json()
    ev = old["hypotheses"][0]["evidence_id"]
    async def model(self,messages,tools):
        if messages[-1]["role"] == "user":
            return _tool_call("record_hypothesis",dict(evidence_id=ev,code="H4",direction="higher"))
        return LLMCallResult(content="缺少新证据")
    monkeypatch.setattr(AsyncLLMClient, "is_real_api", property(lambda self: True))
    monkeypatch.setattr(AsyncLLMClient, "chat_with_tools", model)
    result = client.post("/api/chat", headers=h, json={"session_id":old["session_id"],"message":"再查一次"}).json()
    assert result["status"] == "insufficient_evidence"
    assert not result["hypotheses"] and not result["tool_calls"][0]["ok"]


def test_one_new_direction_without_replaying_old_branches(client, monkeypatch):
    calls = []
    async def model(self,messages,tools):
        calls.append(tools)
        if len(calls)==1:
            return _tool_call("dispatch_analysis", {"tasks":[_sql_task("订单笔数","orders","n"),
                                                             _sql_task("支付笔数","order_payments","n")]})
        if len(calls)==2:
            return _tool_call("dispatch_analysis", {"tasks":[_sql_task("新增卖家","sellers","n")]})
        return LLMCallResult(content="已补充卖家。")
    _, events = _stream(client, monkeypatch, model)
    assert sorted((d["branch_id"], d["batch"]) for k,d in events if k=="tool_call") == [
        ("A1",1), ("A2",1), ("A3",2)]
    assert events[-1][1]["status"] == "ok"
