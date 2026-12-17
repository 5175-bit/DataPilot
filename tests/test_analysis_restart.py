import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import os
from threading import Event
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from datapilot.agent.tools import AnalyticsToolbox
from datapilot.llm.client import AsyncLLMClient, LLMCallResult
from datapilot.main import create_app
from datapilot.models import AnalysisRun
from tests.conftest import login_headers
from tests.test_parallel_analysis import _sql_task, _tool_call


def _stop_during_logistics(url):
    # Only the isolated child exits. The parent opens both databases afresh.
    app = create_app(database_url=url)
    started = Event()
    execute = AnalyticsToolbox.execute

    def slow_logistics(self, name, args):
        if args.get("purpose") == "物流数据":
            started.set()
            Event().wait(30)
        return execute(self, name, args)

    async def plan(self, messages, tools):
        return _tool_call("dispatch_analysis", {"tasks": [
            _sql_task("商品数据", "order_items", "n_items"),
            _sql_task("物流数据", "orders", "n_orders"),
            _sql_task("支付数据", "order_payments", "n_payments"),
        ]})

    async def wait_for_writes():
        with Session(app.state.engine) as db:
            thread = db.exec(select(AnalysisRun)).one().thread_id
        graph, _ = app.state.graph.runtime._shared
        for _ in range(200):
            snap = await graph.aget_state({"configurable": {"thread_id": thread}})
            if {b.job.branch_id for b in snap.values["branch_outcomes"]} == {"A1", "A3"}:
                return True
            await asyncio.sleep(0.025)
        return False

    with (
        patch.object(AsyncLLMClient, "is_real_api", True),
        patch.object(AsyncLLMClient, "chat_with_tools", plan),
        patch.object(AnalyticsToolbox, "execute", slow_logistics),
        TestClient(app) as client,
        ThreadPoolExecutor() as pool,
    ):
        headers = login_headers(client, "analyst")
        pool.submit(client.post, "/api/chat/stream", headers=headers, json={"message": "三路并行分析"})
        if started.wait(10) and client.portal.call(wait_for_writes):
            os._exit(42)


def test_pending_parallel_writes_survive_process_exit(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'restart.db').as_posix()}"
    proc = multiprocessing.get_context("spawn").Process(target=_stop_during_logistics, args=(url,))
    proc.start()
    proc.join(45)
    if proc.is_alive():
        proc.terminate()
        proc.join(5)
    assert proc.exitcode == 42
    calls, turns = [], []
    entered, release = Event(), Event()
    execute = AnalyticsToolbox.execute

    def track(self, name, args):
        calls.append(args["purpose"])
        return execute(self, name, args)

    async def summarize(self, messages, tools):
        turns.append(messages)
        entered.set()
        assert await asyncio.to_thread(release.wait, 10)
        return LLMCallResult(content="三路分析汇总完成。")

    monkeypatch.setattr(AnalyticsToolbox, "execute", track)
    monkeypatch.setattr(AsyncLLMClient, "is_real_api", True)
    monkeypatch.setattr(AsyncLLMClient, "chat_with_tools", summarize)
    app = create_app(database_url=url, auto_seed=False)
    with TestClient(app) as client:
        h = login_headers(client, "analyst")
        m = login_headers(client, "manager")
        session, = client.get("/api/sessions", headers=h).json()
        assert session["can_resume"] and not calls and not turns
        path = "/api/sessions/" + session["id"]
        question, = client.get(path, headers=h).json()["messages"]
        resume = f"{path}/runs/{question['resume_thread_id']}/resume"
        assert client.get(path, headers=m).json()["messages"][0]["resume_thread_id"] is None
        assert client.post(resume, headers=m).status_code == 409
        with ThreadPoolExecutor() as pool:
            first = pool.submit(client.post, resume, headers=h)
            try:
                assert entered.wait(8)
                assert client.post(resume, headers=h).status_code == 409
            finally:
                release.set()
            result = first.result()
        assert result.status_code == 200 and result.json()["status"] == "ok", result.text
        assert client.post(resume, headers=h).status_code == 409
        assert calls == ["物流数据"]
        assert len(turns) == 1
        branches = json.loads(turns[0][-2]["content"])["branches"]
        assert [b["branch_id"] for b in branches] == ["A1", "A2", "A3"]
        assert all(b["has_evidence"] for b in branches)
        original, report = client.get(path, headers=h).json()["messages"]
        assert original["id"] == question["id"] and original["resume_thread_id"] is None
        assert report["content"].startswith("三路分析汇总完成。")
        assert len(report["tool_calls"]) == 3
        assert not client.get("/api/sessions", headers=h).json()[0]["can_resume"]
    app.state.engine.dispose()


def test_resume_report_restores_cards_citations_and_chart(client, monkeypatch):
    h = login_headers(client, "analyst")

    def stop_before_commit(*args):
        raise RuntimeError("interrupted before writing the report")

    with monkeypatch.context() as scoped:
        scoped.setattr(client.app.state.graph, "_finalize", stop_before_commit)
        data = client.post("/api/chat", headers=h, json={"message": "排查订单差评原因"}).json()
    assert data["status"] == "runtime_error"
    path = "/api/sessions/" + data["session_id"]
    partial = client.get(path, headers=h).json()
    assert not partial["hypotheses"]
    thread_id = partial["messages"][0]["resume_thread_id"]
    assert thread_id
    with patch.object(AnalyticsToolbox, "execute", side_effect=AssertionError("replayed tool")) as tools:
        result = client.post(f"{path}/runs/{thread_id}/resume", headers=h)
        tools.assert_not_called()
    assert result.json()["status"] == "ok"
    history = client.get(path, headers=h).json()
    report = history["messages"][-1]
    assert report["chart"]["rows"] and report["citations"]
    assert [c["code"] for c in report["hypotheses"]] == ["H1", "H2", "H3"]
    assert [c["code"] for c in history["hypotheses"]] == ["H1", "H2", "H3"]
    assert all(c["evidence_id"] for c in history["hypotheses"])
    assert [c["node_name"] for c in history["checkpoints"]].count("completed") == 1


def test_timeout_during_resume_keeps_the_last_successful_tool(client, monkeypatch):
    h = login_headers(client, "analyst")
    graph = client.app.state.graph
    ask = graph._ask
    turns = []

    async def plan(self, messages, tools):
        turns.append(messages)
        if len(turns) == 1:
            return _tool_call("run_governed_sql", {"purpose": "订单量", "sql": "SELECT COUNT(*) AS n FROM orders"})
        if len(turns) == 2:
            raise TimeoutError("temporary model error")
        return LLMCallResult(content="已统计订单量。")

    async def stop_after_sql(state, *args):
        if state.tool_calls:
            raise RuntimeError("interrupted after SQL")
        return await ask(state, *args)

    monkeypatch.setattr(AsyncLLMClient, "is_real_api", True)
    monkeypatch.setattr(AsyncLLMClient, "chat_with_tools", plan)
    with monkeypatch.context() as scoped:
        scoped.setattr(graph, "_ask", stop_after_sql)
        data = client.post("/api/chat", headers=h, json={"message": "查询订单量"}).json()
    assert data["status"] == "runtime_error"
    path = "/api/sessions/" + data["session_id"]
    question = client.get(path, headers=h).json()["messages"][0]
    resume = f"{path}/runs/{question['resume_thread_id']}/resume"
    with patch.object(AnalyticsToolbox, "execute", side_effect=AssertionError("replayed SQL")) as tools:
        assert client.post(resume, headers=h).status_code == 409
        assert client.get("/api/sessions", headers=h).json()[0]["can_resume"]
        assert client.post(resume, headers=h).json()["status"] == "ok"
        tools.assert_not_called()
    assert len(turns) == 3 and turns[1] == turns[2]
    assert turns[2][-1]["role"] == "tool"
    report = client.get(path, headers=h).json()["messages"][-1]
    assert report["content"] == "已统计订单量。" and len(report["tool_calls"]) == 1
