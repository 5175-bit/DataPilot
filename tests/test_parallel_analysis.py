from collections import Counter
import json
from threading import Barrier, Lock

from datapilot.agent import tools as analysis_tools
from datapilot.agent.parallel import DISPATCH_TOOL, SUPPLEMENT_TOOL
from datapilot.llm.client import AsyncLLMClient, LLMCallResult
from tests.conftest import login_headers


def _sql_task(title, table, alias):
    return {
        "title": title,
        "tool": "run_governed_sql",
        "arguments": {"purpose": title, "sql": f"SELECT COUNT(*) AS {alias} FROM {table}"},
    }


def _tool_call(name, arguments):
    return LLMCallResult(tool_calls=[{"id": f"call_{name}", "name": name, "arguments": arguments}])


def _stream(client, monkeypatch, model):
    monkeypatch.setattr(AsyncLLMClient, "is_real_api", property(lambda _self: True))
    monkeypatch.setattr(AsyncLLMClient, "chat_with_tools", model)
    headers = login_headers(client, "analyst")
    response = client.post("/api/chat/stream", headers=headers, json={"message": "请分析订单、物流和支付"})
    assert response.status_code == 200
    events = []
    for frame in response.text.strip().split("\n\n"):
        event, data = frame.split("\n", 1)
        events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return headers, events


def test_parallel_branches_overlap_retry_only_timeout_and_supplement_one_branch(client, monkeypatch):
    aliases = ("n_price", "n_delivery", "n_payment", "n_shipping_sample")
    calls = Counter()
    first_batch = Barrier(3, timeout=8)
    lock = Lock()
    execute_sql = analysis_tools.execute_readonly_sql

    def execute_with_one_timeout(engine, sql):
        alias = next(alias for alias in aliases if alias in sql.lower())
        with lock:
            calls[alias] += 1
            attempt = calls[alias]
        if alias != "n_shipping_sample" and attempt == 1:
            first_batch.wait()
        if alias == "n_delivery" and attempt == 1:
            raise TimeoutError("simulated logistics timeout")
        return execute_sql(engine, sql)

    monkeypatch.setattr(analysis_tools, "execute_readonly_sql", execute_with_one_timeout)
    model_calls = []

    async def model(_self, messages, tools):
        model_calls.append(messages)
        if len(model_calls) == 1:
            assert DISPATCH_TOOL in {tool["function"]["name"] for tool in tools}
            return _tool_call(DISPATCH_TOOL, {"tasks": [
                _sql_task("价格数据", "order_items", "n_price"),
                _sql_task("物流数据", "orders", "n_delivery"),
                _sql_task("支付数据", "order_payments", "n_payment"),
            ]})
        observations = [
            json.loads(message["content"])["branches"] for message in messages if message["role"] == "tool"
        ]
        if len(model_calls) == 2:
            assert [item["branch_id"] for item in observations[0]] == ["A1", "A2", "A3"]
            assert all(item["has_evidence"] for item in observations[0])
            task = {"branch_id": "A2", **_sql_task("补查物流样本", "orders", "n_shipping_sample")}
            return _tool_call(SUPPLEMENT_TOOL, {"reason": "需要核对物流样本规模", "tasks": [task]})
        assert len(model_calls) == 3
        assert [len(batch) for batch in observations] == [3, 1]
        assert observations[1][0]["branch_id"] == "A2"
        assert observations[1][0]["has_evidence"]
        return LLMCallResult(content="已经取得三路查询及物流补查结果。")

    headers, events = _stream(client, monkeypatch, model)
    assert calls == {"n_price": 1, "n_delivery": 2, "n_payment": 1, "n_shipping_sample": 1}
    assert len(model_calls) == 3
    outcomes = [data for name, data in events if name == "tool_result"]
    assert all(result["step"] == result["batch"] for result in outcomes)
    assert sorted(
        (result["branch_id"], result["batch"], result["attempt"], result["ok"], result["will_retry"])
        for result in outcomes
    ) == [
        ("A1", 1, 1, True, False), ("A2", 1, 1, False, True), ("A2", 1, 2, True, False),
        ("A2", 2, 1, True, False), ("A3", 1, 1, True, False),
    ]
    answer = "".join(data["delta"] for name, data in events if name == "token")
    assert "已经取得三路查询" in answer
    assert "A2 物流数据：执行 3 次，重试 1 次，补查 1 次" in answer
    assert events[-1][0] == "done"
    assert events[-1][1]["status"] == "ok"
    session_id = events[-1][1]["session_id"]
    history = client.get(f"/api/sessions/{session_id}", headers=headers).json()
    assert len(history["messages"][-1]["tool_calls"]) == 5


def test_parallel_permanent_error_and_unknown_supplement_do_not_rerun_successful_branch(client, monkeypatch):
    steps = []

    async def model(_self, messages, tools):
        steps.append(tools)
        if len(steps) == 1:
            return _tool_call(DISPATCH_TOOL, {"tasks": [
                _sql_task("订单笔数", "orders", "n_orders"),
                {
                    "title": "支付补充数据",
                    "tool": "run_governed_sql",
                    "arguments": {"purpose": "支付明细", "sql": "SELECT missing_metric FROM order_payments"},
                },
            ]})
        if len(steps) == 2:
            observation = json.loads(messages[-2]["content"])["branches"]
            assert [item["has_evidence"] for item in observation] == [True, False]
            task = {"branch_id": "A4", **_sql_task("补查配送", "orders", "n_delivery")}
            return _tool_call(SUPPLEMENT_TOOL, {"reason": "尝试补查未知分支", "tasks": [task]})
        if len(steps) == 3:
            assert [t["function"]["name"] for t in tools] == [SUPPLEMENT_TOOL]
            assert "补查只能指定已有分支" in messages[-2]["content"]
            task = {"branch_id": "A2", **_sql_task("补查支付", "order_payments", "n_payments")}
            return _tool_call(SUPPLEMENT_TOOL, {"reason": "补查正确的支付分支", "tasks": [task]})
        return LLMCallResult(content="订单笔数与支付数量均已查到。")

    _, events = _stream(client, monkeypatch, model)
    calls = [data for name, data in events if name == "tool_call"]
    assert sorted((call["branch_id"], call["attempt"]) for call in calls) == [("A1", 1), ("A2", 1), ("A2", 1)]
    answer = "".join(data["delta"] for name, data in events if name == "token")
    assert "支付数量均已查到" in answer
    assert "A2 支付补充数据：执行 2 次，重试 0 次，补查 1 次，最后一次取得证据" in answer
    assert events[-1][1]["status"] == "ok"


def test_parallel_plan_rejects_approval_action_before_dispatch(client, monkeypatch):
    model_calls = []

    async def model(_self, messages, tools):
        model_calls.append(messages)
        if len(model_calls) == 1:
            return _tool_call(DISPATCH_TOOL, {"tasks": [
                _sql_task("订单数量", "orders", "n_orders"),
                {
                    "title": "申请导出",
                    "tool": "request_sensitive_export",
                    "arguments": {"purpose": "验证导出申请", "sql_query": "SELECT order_id FROM orders"},
                },
            ]})
        assert "分析计划未执行" in messages[-2]["content"]
        return LLMCallResult(content="这个请求无法作为并行只读任务执行。")

    headers, events = _stream(client, monkeypatch, model)
    assert len(model_calls) == 3
    assert all(name != "tool_call" for name, _ in events)
    assert client.get("/api/approvals", headers=headers).json() == []


def test_followup_plan_missing_tool_is_repaired_or_reported_partial(client, monkeypatch):
    for repair_succeeds in (True, False):
        turns = []

        async def model(self, messages, tools):
            turns.append(self.required_tool)
            if len(turns) == 1:
                return _tool_call(DISPATCH_TOOL, {"tasks": [
                    _sql_task("订单总数", "orders", "n_orders"),
                    _sql_task("评价总数", "order_reviews", "n_reviews"),
                ]})
            task = _sql_task("州级分布", "customers", "n_customers")
            if len(turns) == 2:
                task.pop("tool")
            elif self.required_tool:
                assert self.required_tool == DISPATCH_TOOL
                assert "tasks.0.tool" in messages[-2]["content"]
                if not repair_succeeds:
                    task.pop("tool")
            else:
                return LLMCallResult(content="已完成补充查询。")
            return _tool_call(DISPATCH_TOOL, {"tasks": [task]})

        headers, events = _stream(client, monkeypatch, model)
        calls = [v for name,v in events if name == "tool_call"]
        assert [(v["branch_id"],v["batch"]) for v in calls][:2] == [("A1",1),("A2",1)]
        assert sum(v["batch"] == 1 for v in calls) == 2
        status = "ok" if repair_succeeds else "partial_evidence"
        assert events[-1][1]["status"] == status
        assert next(v["status"] for name,v in events if name == "trace") == status
        assert sum(v["batch"] == 2 for v in calls) == int(repair_succeeds)
        assert turns.count(DISPATCH_TOOL) == (1 if repair_succeeds else 2)
        answer = "".join(v["delta"] for name,v in events if name=="token")
        assert ("未执行对应查询" in answer) != repair_succeeds


def test_tool_markup_is_not_streamed_when_split_between_chunks(client, monkeypatch):
    async def model(self, messages, tools):
        for chunk in ["准备下钻。", "<｜｜DS", "ML｜｜ calls>", "伪造工具协议"]:
            self.on_text(chunk)
        return LLMCallResult(content="准备下钻。<｜｜DSML｜｜ calls>伪造工具协议")
    _, events = _stream(client, monkeypatch, model)
    tokens = "".join(v["delta"] for name,v in events if name=="token")
    assert "DS" not in tokens and "伪造工具协议" not in tokens
    assert events[-1][1]["status"] == "model_error"
