import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from fastapi.testclient import TestClient
from sqlalchemy import text

from datapilot.llm.client import AsyncLLMClient, LLMCallResult
from datapilot.main import create_app
from tests.conftest import login_headers
from tests.test_parallel_analysis import _tool_call


def scripted(monkeypatch, model):
    monkeypatch.setattr(AsyncLLMClient, "is_real_api", property(lambda self: True))
    monkeypatch.setattr(AsyncLLMClient, "chat_with_tools", model)


def test_retry_only_post_approval_model_step_across_restart(client, monkeypatch):
    turns = []

    async def model(self, messages, tools):
        turns.append(messages)
        if len(turns) == 1:
            return _tool_call("request_sensitive_export", {
                "purpose": "回访研究申请", "sql_query": "SELECT customer_unique_id FROM customers LIMIT 2"})
        if len(turns) == 2:
            return _tool_call("run_governed_sql", {
                "purpose": "订单统计", "sql": "SELECT COUNT(*) AS n FROM orders"})
        if len(turns) == 3:
            raise TimeoutError()
        return LLMCallResult(content="继续完成回访方案。")

    scripted(monkeypatch, model)
    h = login_headers(client, "analyst")
    m = login_headers(client, "manager")
    first = client.post("/api/chat", headers=h, json={"message":"导出明细，批准后分析订单"}).json()
    path = "/api/approvals/" + first["approval_id"]
    assert client.post(path+"/resume",headers=h).status_code == 409
    result = client.post(path+"/decision",headers=m,json={"decision":"approved"}).json()
    assert result["resume_status"] == "model_error"
    assert client.get(path+"/download",headers=h).status_code == 200
    app = create_app(database_url=str(client.app.state.engine.url), auto_seed=False)
    with TestClient(app) as after:
        assert after.get("/api/approvals",headers=h).json()[0]["can_resume"]
        result = after.post(path+"/resume", headers=h)
        assert result.status_code == 200 and result.json()["resume_status"] == "ok", result.text
        assert after.post(path+"/resume", headers=m).status_code == 409
        assert after.post(path+"/decision",headers=m,json={"decision":"rejected"}).status_code == 409
        history = after.get("/api/sessions/"+first["session_id"],headers=h).json()
        assert history["messages"][-1]["content"] == "继续完成回访方案。"
        records = [t["tool"] for msg in history["messages"] for t in msg["tool_calls"]]
        assert records == ["request_sensitive_export","run_governed_sql"]
        assert len(turns) == 4 and "240" in str(turns[3])
    app.state.engine.dispose()


def test_same_count_but_changed_export_is_not_downloaded(client):
    h = login_headers(client, "analyst")
    m = login_headers(client, "manager")
    data = client.post("/api/chat",headers=h,json={"message":"导出差评客户明细"}).json()
    path = "/api/approvals/" + data["approval_id"]
    assert client.post(path+"/decision",headers=m,json={"decision":"approved"}).status_code == 200
    assert client.get(path+"/download",headers=h).status_code == 200
    with client.app.state.engine.begin() as conn:
        conn.execute(text("UPDATE customers SET customer_zip_code_prefix='10001'"))
    changed = client.get(path+"/download",headers=h)
    assert changed.status_code == 409
    assert "重新申请" in changed.json()["detail"]


def test_concurrent_runs_are_isolated_and_same_session_busy(client, monkeypatch):
    h = login_headers(client, "analyst")
    sid = client.post("/api/chat",headers=h,json={"message":"各品类 GMV"}).json()["session_id"]
    entered, finish = Event(), Event()

    async def model(self, messages, tools):
        question = messages[-1]["content"]
        if question == "第一轮":
            entered.set()
            await asyncio.to_thread(finish.wait, 8)
        self.on_text(question)
        return LLMCallResult(content=question)

    scripted(monkeypatch, model)
    def send(msg, session_id=None, url="/api/chat"):
        return client.post(url, headers=h, json={"message":msg,"session_id":session_id})
    with ThreadPoolExecutor() as executor:
        first = executor.submit(send, "第一轮", sid)
        try:
            assert entered.wait(6)
            assert send("重叠问题",sid,"/api/chat/stream").status_code == 409
            assert send("另一会话").json()["answer"] == "另一会话"
        finally:
            finish.set()
        assert first.result().json()["answer"] == "第一轮"
    assert send("后续问题", sid).status_code == 200
    history = client.get("/api/sessions/"+sid,headers=h).json()
    assert all(m["content"]!="重叠问题" for m in history["messages"])


def test_bounded_sql_clears_progress_hook_and_readonly_mode(client):
    import pytest
    from datapilot.db import execute_readonly_sql
    engine = client.app.state.engine
    with pytest.raises(TimeoutError):
        execute_readonly_sql(engine, "SELECT COUNT(*) FROM orders a JOIN orders b ON a.order_id <> b.order_id",
                             timeout_sec=0)
    assert execute_readonly_sql(engine, "SELECT COUNT(*) AS n FROM orders") == [{"n": 240}]
    with engine.begin() as conn:
        conn.execute(text("UPDATE orders SET order_status=order_status WHERE 1=0"))


def test_observation_is_valid_json_and_retains_evidence():
    import json
    from datapilot.agent.memory import truncate_observation
    value = {"safe_sql": "long"*2000, "rows_preview": [{"n":i} for i in range(500)],
             "evidence_id":"ev_a", "p_value":0.001, "ok":True}
    raw = truncate_observation(value, max_chars=320)
    observed = json.loads(raw)
    assert len(raw) <= 320 and observed["truncated"]
    assert observed["p_value"] == 0.001 and observed["evidence_id"]=="ev_a"
    assert observed["rows_preview"][0] == {"n": 0}


def test_sequential_partial_evidence_and_query_label_dedup(client, monkeypatch):
    counter = []
    async def model(self, messages, tools):
        counter.append(1)
        if len(counter) == 1:
            return _tool_call("run_governed_sql",{"purpose":"订单数量","sql":"SELECT COUNT(*) AS n FROM orders"})
        if len(counter) == 2:
            return _tool_call("run_governed_sql",{"purpose":"订单总数","sql":"SELECT COUNT(*) AS n FROM orders;"})
        if len(counter) == 3:
            return _tool_call("run_governed_sql",{"purpose":"空均值","sql":"SELECT AVG(price) AS p FROM order_items WHERE price < 0"})
        return LLMCallResult(content="仅取得订单总数。")
    scripted(monkeypatch, model)
    data = client.post("/api/chat", headers=login_headers(client, "analyst"),json={"message":"订单数与均价"}).json()
    assert "已执行过" in data["tool_calls"][1]["result"]["error"]
    assert data["status"] == data["trace"]["status"] == "partial_evidence"
    assert "部分指标缺失" in data["answer"]


def test_retry_budget_does_not_change_rejection(client, monkeypatch):
    async def model(self,messages,tools):
        if messages[-1]["role"]=="user":
            return _tool_call("request_sensitive_export", {
                "purpose":"等待审批测试","sql_query":"SELECT order_id FROM orders LIMIT 1"})
        raise TimeoutError()
    scripted(monkeypatch, model)
    h = login_headers(client, "analyst")
    first = client.post("/api/chat", headers=h, json={"message":"申请导出明细"}).json()
    path = "/api/approvals/" + first["approval_id"]
    decision = client.post(path+"/decision", headers=login_headers(client,"manager"), json={"decision":"rejected"})
    assert decision.json()["can_resume"]
    assert client.post(path+"/resume",headers=h).json()["can_resume"]
    assert not client.post(path+"/resume",headers=h).json()["can_resume"]
    assert client.post(path+"/resume",headers=h).status_code == 409
    assert client.get(path+"/download",headers=h).status_code == 409


def test_cancelled_claim_can_be_recovered_only_if_waiting(client):
    from sqlmodel import Session
    from datapilot.agent.approvals import claim_resume, resume_export_approval
    from datapilot.models import ExportApproval, User

    h = login_headers(client,"analyst")
    first = client.post("/api/chat", headers=h, json={"message":"导出差评明细"}).json()
    aid = first["approval_id"]
    with Session(client.app.state.engine) as db:
        resume_export_approval(db, db.get(ExportApproval, aid), "approved", "", db.get(User, "usr_manager"))
        claim_resume(db, aid)
    app = create_app(database_url=str(client.app.state.engine.url), auto_seed=False)
    with TestClient(app) as restarted:
        assert restarted.get("/api/approvals",headers=h).json()[0]["can_resume"]
        assert restarted.post(f"/api/approvals/{aid}/resume", headers=h).json()["resume_status"]=="ok"
    app.state.engine.dispose()


def test_unexpected_node_failure_closes_stream_and_releases_reservation(client, monkeypatch):
    import json
    from datapilot.agent import graph
    h = login_headers(client, "analyst")
    def fail(*args):
        raise RuntimeError("internal-test-only")
    with monkeypatch.context() as scoped:
        scoped.setattr(graph,"analyze",fail)
        response = client.post("/api/chat/stream",headers=h,json={"message":"各品类 GMV"})
    frames = [frame.split("\n",1) for frame in response.text.strip().split("\n\n")]
    assert [name for name,_ in frames][-2:] == ["event: trace","event: done"]
    assert "internal-test-only" not in response.text
    done = json.loads(frames[-1][1].removeprefix("data: "))
    assert done["status"] == "runtime_error"
    r = client.post("/api/chat",headers=h,json={"message":"各品类 GMV","session_id":done["session_id"]})
    assert r.json()["status"] == "ok"
