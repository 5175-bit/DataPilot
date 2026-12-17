from __future__ import annotations

import asyncio
from dataclasses import replace
import httpx
import pytest
from sqlmodel import Session, select

from datapilot.agent.tools import AnalyticsToolbox, openai_tool_schemas
from datapilot.db import make_engine
from datapilot.llm.client import AsyncLLMClient
from datapilot.models import AnalysisSession, User
from datapilot.rag.retriever import MetricRetriever
from datapilot.settings import Settings
from scripts.prepare_olist import seed_olist_analytics


def _make_response(status_code: int, json_body: dict) -> httpx.Response:
    req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    return httpx.Response(status_code=status_code, json=json_body, request=req)


def test_llm_client_does_not_retry_on_401_but_retries_on_429(monkeypatch):
    settings = replace(
        Settings.load(),
        llm_mode="api",
        llm_base_url="https://api.example.com/v1",
        llm_api_key="dummy-test-key",
        llm_model="deepseek-chat",
    )
    client = AsyncLLMClient(settings)

    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    calls_401 = {"n": 0}

    async def fake_post_401(self, url, headers=None, json=None):
        calls_401["n"] += 1
        return _make_response(401, {"error": {"message": "Invalid API key"}})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post_401)
    with pytest.raises(RuntimeError, match="云端模型调用失败"):
        asyncio.run(client.chat_with_tools([{"role": "user", "content": "hi"}], []))
    assert calls_401["n"] == 1

    calls_429 = {"n": 0}

    async def fake_post_429(self, url, headers=None, json=None):
        calls_429["n"] += 1
        if calls_429["n"] < 3:
            return _make_response(429, {"error": {"message": "Rate limited"}})
        return _make_response(
            200,
            {
                "choices": [{"message": {"content": "ok", "tool_calls": []}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post_429)
    res = asyncio.run(client.chat_with_tools([{"role": "user", "content": "hi"}], []))
    assert calls_429["n"] == 3
    assert res.content == "ok"


def test_data_quality_profile_normal_bad_args_and_failure_paths(tmp_path):
    tool_names = [item["function"]["name"] for item in openai_tool_schemas()]
    assert "run_data_quality_profile" in tool_names

    db_url = f"sqlite:///{(tmp_path / 'dq_test.db').as_posix()}"
    engine = make_engine(db_url)
    seed_olist_analytics(engine)
    settings = Settings.load(database_url=db_url)
    retriever = MetricRetriever(embedding_model_path=None)

    try:
        with Session(engine) as db:
            analyst = db.exec(select(User).where(User.username == "analyst")).first()
            sess = AnalysisSession(user_id=analyst.id, title="dq-test")
            db.add(sess)
            db.commit()
            db.refresh(sess)
            tb = AnalyticsToolbox(engine, db, analyst, sess.id, settings, retriever)

            ok_res = tb.execute(
                "run_data_quality_profile",
                {"sql": "SELECT price FROM order_items", "value_col": "price"},
            )
            assert ok_res["ok"] is True
            assert ok_res["valid_count"] > 10
            assert ok_res["q1"] <= ok_res["median"] <= ok_res["q3"]
            assert ok_res["outlier_count"] >= 0
            assert "MET-008" in tb.citations

            bad_extra = tb.execute(
                "run_data_quality_profile",
                {"sql": "SELECT price FROM order_items", "value_col": "price", "extra_flag": True},
            )
            assert bad_extra["ok"] is False
            assert "参数校验失败" in bad_extra["error"]

            bad_mult = tb.execute(
                "run_data_quality_profile",
                {"sql": "SELECT price FROM order_items", "value_col": "price", "iqr_multiplier": 0.2},
            )
            assert bad_mult["ok"] is False

            missing_col = tb.execute(
                "run_data_quality_profile",
                {"sql": "SELECT price FROM order_items", "value_col": "non_existent"},
            )
            assert missing_col["ok"] is False
            assert "不存在列" in missing_col["error"]

            non_numeric = tb.execute(
                "run_data_quality_profile",
                {"sql": "SELECT order_status FROM orders", "value_col": "order_status"},
            )
            assert non_numeric["ok"] is False
            assert "非数值内容" in non_numeric["error"]

            blocked_drop = tb.execute(
                "run_data_quality_profile",
                {"sql": "DROP TABLE order_items", "value_col": "price"},
            )
            assert blocked_drop["ok"] is False
            assert blocked_drop.get("blocked_by_ast_guard") is True

            blocked_pii = tb.execute(
                "run_data_quality_profile",
                {"sql": "SELECT customer_unique_id FROM customers", "value_col": "customer_unique_id"},
            )
            assert blocked_pii["ok"] is False
            assert blocked_pii.get("blocked_by_ast_guard") is True

            empty_res = tb.execute(
                "run_data_quality_profile",
                {"sql": "SELECT price FROM order_items WHERE price < 0", "value_col": "price"},
            )
            assert empty_res["ok"] is False
            assert "查询结果为空" in empty_res["error"]

            too_few = tb.execute(
                "run_data_quality_profile",
                {"sql": "SELECT price FROM order_items LIMIT 2", "value_col": "price"},
            )
            assert too_few["ok"] is False
            assert "不足 3 个" in too_few["error"]

            bad_ttest_sql = tb.execute(
                "run_welch_ttest",
                {
                    "sql": "SELECT no_such_col, price FROM order_items",
                    "group_col": "no_such_col",
                    "value_col": "price",
                    "group_a_value": "a",
                    "group_b_value": "b",
                },
            )
            assert bad_ttest_sql["ok"] is False
            assert "执行报错" in bad_ttest_sql["error"]

            bad_corr_col = tb.execute(
                "run_correlation_or_pareto",
                {
                    "mode": "correlation",
                    "sql": "SELECT price FROM order_items",
                    "col_x": "price",
                    "col_y": "missing_col",
                },
            )
            assert bad_corr_col["ok"] is False
            assert "缺少列" in bad_corr_col["error"]
    finally:
        engine.dispose()


def test_cloud_api_loop_forces_wrap_up_when_max_steps_reached(tmp_path, monkeypatch):
    from datapilot.agent.graph import DataPilotGraph
    from datapilot.llm.client import LLMCallResult

    db_url = f"sqlite:///{(tmp_path / 'wrap_test.db').as_posix()}"
    engine = make_engine(db_url)
    seed_olist_analytics(engine)
    settings = replace(
        Settings.load(database_url=db_url),
        llm_mode="api",
        llm_api_key="dummy-test-key",
        llm_model="deepseek-chat",
    )
    retriever = MetricRetriever(embedding_model_path=None)
    graph = DataPilotGraph(engine, settings, retriever)

    call_log = {"n": 0, "wrap_tools": None}

    async def fake_chat_with_tools(messages, tools, temperature=0.1):
        call_log["n"] += 1
        if not tools:
            call_log["wrap_tools"] = tools
            return LLMCallResult(
                content="【强制收尾总结】基于前 8 步证据，物流延迟与低分显著相关。",
                tool_calls=[],
                prompt_tokens=20,
                completion_tokens=10,
                total_tokens=30,
            )
        return LLMCallResult(
            content="",
            tool_calls=[
                {
                    "id": f"call_{call_log['n']}",
                    "name": "search_metric_dictionary",
                    "arguments": {"query": f"差评率口径 {call_log['n']}", "k": 1},
                }
            ],
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        )

    monkeypatch.setattr(graph.llm, "chat_with_tools", fake_chat_with_tools)

    async def _run():
        events = []
        with Session(engine) as db:
            analyst = db.exec(select(User).where(User.username == "analyst")).first()
            sess = AnalysisSession(user_id=analyst.id, title="wrap-test")
            db.add(sess)
            db.commit()
            db.refresh(sess)
            async for evt in graph.run_stream(db, analyst, sess, "帮我排查差评原因"):
                events.append(evt)
        return events

    try:
        events = asyncio.run(_run())
        assert call_log["n"] == 9  # 8 步探索 + 1 次强制收尾
        assert call_log["wrap_tools"] == []
        tokens = "".join(e["data"]["delta"] for e in events if e["event"] == "token")
        assert "强制收尾总结" in tokens
        done_evt = [e for e in events if e["event"] == "done"][-1]
        assert done_evt["data"]["status"] == "max_steps_reached"
    finally:
        engine.dispose()


def test_statistical_tools_reject_oversized_samples(client):
    app = client.app.state
    sql = "SELECT a.price AS x, b.price AS y FROM order_items a CROSS JOIN order_items b"
    with Session(app.engine) as db:
        user = db.get(User, "usr_analyst")
        tools = AnalyticsToolbox(app.engine, db, user, "sample", app.settings, app.retriever)
        cases = [
            ("run_data_quality_profile", {"value_col": "x"}),
            ("run_correlation_or_pareto", {"mode": "correlation", "col_x": "x", "col_y": "y"}),
            ("run_welch_ttest", {"group_col": "x", "value_col": "y", "group_a_value": "1", "group_b_value": "2"}),
        ]
        for name, args in cases:
            result = tools.execute(name, {"sql": sql, **args})
            assert not result["ok"] and result["truncated_sample"]
        assert not tools.evidence
        bounded = tools.execute("run_data_quality_profile", {"sql": sql + " LIMIT 5000", "value_col": "x"})
        assert bounded["ok"] and bounded["valid_count"] == 5000
