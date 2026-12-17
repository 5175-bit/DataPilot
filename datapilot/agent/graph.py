"""用 LangGraph 编排分析、审批与流式响应。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from copy import copy

from anyio import to_thread
from dataclasses import dataclass, field, replace
from functools import partial
import json
import logging
from operator import add
import re
from time import perf_counter
from typing import Annotated, Any

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, Send, StreamWriter, interrupt
from sqlalchemy import delete
from sqlalchemy.orm import load_only
from pydantic import ValidationError
from sqlmodel import Session, select

from ..db import is_transient_query_error
from ..llm.client import AsyncLLMClient, LLMCallResult, TOOL_MARKUP_PREFIXES, contains_tool_markup
from ..models import (
    AgentTrace,
    AnalysisMessage,
    AnalysisRun,
    AnalysisSession,
    ExportApproval,
    GraphCheckpoint,
    HypothesisRecord,
    User,
    new_id,
    utcnow,
)
from ..rag.retriever import MetricRetriever
from ..settings import Settings
from .guardrails import inspect_user_question
from .evidence import DATA_TOOLS, STAT_TOOLS, coverage, usable
from .offline import analyze
from .runtime import WorkflowRuntime
from .memory import HISTORY_LIMIT, build_context_messages, truncate_observation
from .parallel import (
    ADDITIONAL_SCHEMA,
    AdditionalPlan,
    DISPATCH_SCHEMA,
    DISPATCH_TOOL,
    MAX_ATTEMPTS,
    MAX_BATCHES,
    SUPPLEMENT_SCHEMA,
    SUPPLEMENT_TOOL,
    BranchJob,
    BranchOutcome,
    DispatchPlan,
    EvidencePlan,
    WorkerInput,
    WorkerState,
    tool_signature,
)
from .tools import AnalyticsToolbox, openai_tool_schemas
from .approvals import resume_export_approval as resume_export_approval, MAX_RESUME_ATTEMPTS

SYSTEM_PROMPT = """你是 DataPilot 经营分析师。先查 search_metric_dictionary 明确口径，必要时 inspect_schema。
经营指标、检验和占比必须来自工具，引用真实 [MET-xxx] 与证据编号。不能从观测关联推断因果。
对归因问题提出竞争性假设。独立的 2 至 4 项只读分析用 dispatch_analysis 单独分发，依赖前序结果的任务分轮执行。
用 record_hypothesis 引用支持单一假设的统计工具 evidence_id，提供编号和预期方向。后端判定结论，不能自填 p 值。
支付方式与差评率用 payment_bad_review_rates（可纳入并行计划）。若先描述，可用 test 模式补查。引用该工具的证据和 Holm 校正结果直接报告各方式的对照，勿为此工具的证据调用 record_hypothesis。差评率必须直接计算 1–2 星订单比例，禁止从平均评分推断或换算。
有条件下钻时先检查条件，仍需要的分析必须实际调用工具并取回结果。发给用户的正文不得含函数调用标记。
显著性与方向都符合时才能支持假设。不显著时保留不确定性。仅对可加非负量做帕累托。
需要更多证据可补查旧分支、规划新分支或选择其他工具。仅在用户明确要求导出时申请 request_sensitive_export，
同一任务仅申请一次，审批后按决定继续未完成部分，不输出敏感明细。最终答复写结论、依据、局限，执行记录由后端提供。"""

MAX_STEPS = 8
MAX_CALLS = 32
MAX_PLAN_REPAIRS = 2
EVIDENCE_PROMPT = """复核所有已获得证据。空值、失败、截断、无效检验不能作为结论依据。
只补查已有分支时单独使用 collect_more_evidence；新方向可单独 dispatch_analysis 或调用普通工具，
包括记录假设、申请导出。完成任务后直接总结，明确证据缺口，不编造执行过程。"""


@dataclass
class GraphState:
    session_id: str
    question: str
    thread_id: str = ""
    error_status: str = ""
    streamed: str = ""
    resumed: bool = False
    resume_id: str | None = None
    resume_attempt: int = 0
    prior_calls: int = 0
    prior_cards: int = 0
    engine: str = "mock_simulator"
    model: str = "mock-datapilot-sim"
    guardrail_passed: bool = False
    blocked: bool = False
    interrupted: bool = False
    max_steps_reached: bool = False
    approval_id: str | None = None
    final_answer: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    citation_ids: list[str] = field(default_factory=list)
    last_chart: dict = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    ttft_ms: float = 0.0
    estimated_cost_usd: float = 0.0
    messages: list[dict[str, Any]] = field(default_factory=list)
    step_no: int = 0
    pending_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    seen_signatures: set[str] = field(default_factory=set)
    parallel_batch: list[BranchJob] = field(default_factory=list)
    batch_no: int = 0
    plan_error: str = ""
    repair_tool: str = ""
    plan_repairs: int = 0
    branch_outcomes: Annotated[list[BranchOutcome], add] = field(default_factory=list)


@dataclass(frozen=True)
class RunContext:
    db: Session
    user: User
    session: AnalysisSession
    history: list[AnalysisMessage]
    toolbox: AnalyticsToolbox
    started: float
    recovering: bool = False


@dataclass(frozen=True)
class BranchContext:
    user: User
    session_id: str
    emit: StreamWriter


def _tool_artifacts(toolbox: AnalyticsToolbox) -> dict:
    return {"citation_ids": list(toolbox.citations), "last_chart": toolbox.last_chart}


def validation_detail(exc: ValidationError) -> str:
    errors = exc.errors(include_url=False, include_input=False)
    return "；".join(f"{'.'.join(map(str, item['loc'])) or 'plan'}: {item['msg']}" for item in errors)[:800]


def _usage_update(state: GraphState, result: LLMCallResult) -> dict[str, Any]:
    return {
        "prompt_tokens": state.prompt_tokens + result.prompt_tokens,
        "completion_tokens": state.completion_tokens + result.completion_tokens,
        "total_tokens": state.total_tokens + result.total_tokens,
        "estimated_cost_usd": state.estimated_cost_usd + result.estimated_cost_usd,
    }


def _assistant_message(result: LLMCallResult) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": result.content or None,
        "tool_calls": [
            {
                "id": call["id"], "type": "function",
                "function": {
                    "name": call["name"],
                    "arguments": json.dumps(call["arguments"], ensure_ascii=False),
                },
            }
            for call in result.tool_calls
        ],
    }


def _checkpoint(db: Session, state: GraphState, node: str, step_idx: int, interrupted: bool = False, approval_id: str | None = None) -> None:
    cp = GraphCheckpoint(
        session_id=state.session_id,
        step_index=step_idx,
        node_name=node,
        interrupted=interrupted,
        approval_id=approval_id,
        state_json={
            "question": state.question,
            "thread_id": state.thread_id,
            "engine": state.engine,
            "blocked": state.blocked,
            "interrupted": interrupted,
            "approval_id": approval_id,
            "tool_count": len(state.tool_calls),
        },
    )
    db.add(cp)
    if not state.interrupted and node != "completed":
        db.commit()


class DataPilotGraph:
    def __init__(self, engine, settings: Settings, retriever: MetricRetriever):
        self.engine = engine
        self.settings = settings
        self.retriever = retriever
        self.llm = AsyncLLMClient(settings)
        self.tool_schemas = [*openai_tool_schemas(), DISPATCH_SCHEMA]

        worker = StateGraph(WorkerState, context_schema=BranchContext)
        worker.add_node("query", self._query_attempt)
        worker.add_edge(START, "query")
        worker.add_conditional_edges(
            "query", lambda state: state["attempts"][-1]["will_retry"], {True: "query", False: END},
        )
        self.branch_workflow = worker.compile()

        workflow = StateGraph(GraphState, context_schema=RunContext)
        workflow.add_node("guardrail", self._guardrail)
        workflow.add_node("context", self._load_context)
        workflow.add_node("plan", self._plan)
        workflow.add_node("tools", self._execute_tools)
        workflow.add_node("wrap_up", self._wrap_up)
        workflow.add_node("prepare_parallel", self._prepare_parallel)
        workflow.add_node("analysis_worker", self._analysis_worker, input_schema=WorkerInput)
        workflow.add_node("review_evidence", self._review_evidence)
        workflow.add_node("repair_parallel", self._repair_parallel)
        workflow.add_node("summarize_parallel", self._summarize_parallel)
        for scenario in ("export", "cancellation", "reviews", "gmv"):
            workflow.add_node(f"mock_{scenario}", partial(self._run_mock, scenario))
            workflow.add_edge(f"mock_{scenario}", "approval_gate")
        workflow.add_node("approval_gate", self._approval_gate)
        workflow.add_node("report", self._report)
        workflow.add_edge(START, "guardrail")
        workflow.add_conditional_edges(
            "guardrail", lambda state: state.guardrail_passed, {True: "context", False: "report"}
        )
        workflow.add_conditional_edges(
            "context",
            self._after_context,
            ["plan", "mock_export", "mock_cancellation", "mock_reviews", "mock_gmv"],
        )
        workflow.add_conditional_edges(
            "plan", self._after_plan, ["tools", "prepare_parallel", "approval_gate"]
        )
        workflow.add_conditional_edges(
            "tools", self._after_tools, ["approval_gate", "wrap_up", "plan"]
        )
        workflow.add_conditional_edges(
            "prepare_parallel", self._dispatch_workers, ["analysis_worker", "repair_parallel", "summarize_parallel"],
        )
        workflow.add_edge("analysis_worker", "review_evidence")
        workflow.add_conditional_edges(
            "review_evidence", self._after_plan, ["tools", "prepare_parallel", "approval_gate"],
        )
        workflow.add_conditional_edges(
            "repair_parallel", self._after_repair, ["prepare_parallel", "repair_parallel", "summarize_parallel"],
        )
        workflow.add_edge("summarize_parallel", "approval_gate")
        workflow.add_edge("wrap_up", "approval_gate")
        workflow.add_edge("approval_gate", "report")
        workflow.add_node("await_decision", self._await_decision)
        workflow.add_node("await_retry", self._await_retry)
        workflow.add_conditional_edges("report", self._after_report, ["await_decision", "await_retry", END])
        workflow.add_conditional_edges("await_retry", self._after_resume, ["plan", "wrap_up", "approval_gate"])
        workflow.add_conditional_edges("await_decision", self._after_resume, ["plan", "wrap_up", "approval_gate"])
        self.runtime = WorkflowRuntime(workflow, engine, settings)

    @staticmethod
    def _after_context(state: GraphState) -> str:
        if state.engine == "cloud_api_agent":
            return "plan"
        for scenario, pattern in (
            ("export", r"导出|下载.*明细|客户唯一|邮编明细|export"),
            ("cancellation", r"取消|运费|弃单|cancel|freight"),
            ("reviews", r"差评|评分|满意度|为什么.*低|根因|诊断|排查|review"),
        ):
            if re.search(pattern, state.question, re.I):
                return f"mock_{scenario}"
        return "mock_gmv"

    @staticmethod
    def _after_plan(state: GraphState) -> str:
        calls = state.pending_tool_calls
        if not calls:
            return "approval_gate"
        if len(calls) == 1 and calls[0]["name"] in (DISPATCH_TOOL, SUPPLEMENT_TOOL):
            return "prepare_parallel"
        return "tools"

    @staticmethod
    def _after_tools(state: GraphState) -> str:
        if state.interrupted:
            return "approval_gate"
        if state.step_no >= MAX_STEPS or len(state.tool_calls) >= MAX_CALLS:
            return "wrap_up"
        return "plan"

    @staticmethod
    def _after_resume(state: GraphState) -> str:
        if state.engine != "cloud_api_agent" or state.error_status:
            return "approval_gate"
        return DataPilotGraph._after_tools(state)

    @staticmethod
    def _after_report(state: GraphState) -> str:
        if state.interrupted:
            return "await_decision"
        if (state.resumed and state.error_status in {"model_error", "summary_error"}
                and state.resume_attempt < MAX_RESUME_ATTEMPTS):
            return "await_retry"
        return END

    @staticmethod
    def _await_retry(state: GraphState) -> dict:
        # The failed model turn did not commit an assistant tool request. Continue with
        # the existing observations, never replay the approval or prior writes.
        outcome = interrupt({"approval_id": state.resume_id, "session_id": state.session_id, "retry": True})
        if outcome["approval_id"] != state.resume_id:
            raise ValueError("重试与原审批不匹配")
        return {
            "resume_attempt": state.resume_attempt + 1, "error_status": "", "streamed": "",
            "final_answer": "", "prior_calls": len(state.tool_calls),
            "prior_cards": sum(bool(c["result"].get("hypothesis")) for c in state.tool_calls),
            "steps": [{"node": "resume_retry", "attempt": state.resume_attempt + 1}],
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "ttft_ms": 0.0, "estimated_cost_usd": 0.0,
        }

    @staticmethod
    def _await_decision(state: GraphState) -> dict:
        outcome = interrupt({"approval_id": state.approval_id, "session_id": state.session_id})
        if outcome["approval_id"] != state.approval_id or outcome["status"] not in ("approved", "rejected"):
            raise ValueError("审批决定与本次中断不匹配。")
        approved = outcome["status"] == "approved"
        text = "已批准，可在审批中心下载 CSV。" if approved else "已驳回，不能下载该明细。"
        notice = f"导出申请 {state.approval_id} {text}"
        return {
            "approval_id": None, "interrupted": False, "resumed": True,
            "resume_id": state.approval_id, "resume_attempt": 1,
            "prior_calls": len(state.tool_calls),
            "prior_cards": sum(bool(c["result"].get("hypothesis")) for c in state.tool_calls),
            "steps": [{"node": "resume", "decision": outcome["status"]}],
            "messages": [*state.messages, {"role": "system", "content": notice + "继续原问题尚未完成的分析，禁止再次申请导出。"}],
            "final_answer": notice, "streamed": "", "ttft_ms": 0.0,
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "estimated_cost_usd": 0.0,
        }

    async def run_stream(
        self,
        db: Session,
        user: User,
        session_obj: AnalysisSession,
        question: str,
    ) -> AsyncGenerator[dict[str, Any], None]:
        started = perf_counter()
        use_api = self.llm.is_real_api
        state = GraphState(
            session_id=session_obj.id,
            question=question, thread_id=new_id("run"),
            engine="cloud_api_agent" if use_api else "mock_simulator",
            model=self.settings.llm_model if use_api else "mock-datapilot-sim",
        )
        toolbox = AnalyticsToolbox(self.engine, db, user, session_obj.id, self.settings, self.retriever)
        toolbox.defer_writes = True
        history = list(
            db.exec(select(AnalysisMessage).where(AnalysisMessage.session_id == session_obj.id)
                    .options(load_only(AnalysisMessage.content, AnalysisMessage.role))
                    .order_by(AnalysisMessage.created_at.desc()).limit(HISTORY_LIMIT)).all()
        )[::-1]
        if not history and session_obj.title == "新经营诊断会话":
            session_obj.title = question[:36]

        message = AnalysisMessage(session_id=session_obj.id, role="user", content=question)
        db.add(message)
        db.flush()
        db.add(AnalysisRun(thread_id=state.thread_id, session_id=session_obj.id,
                           user_id=user.id, message_id=message.id))
        session_obj.updated_at = utcnow()
        db.add(session_obj)
        db.commit()

        context = RunContext(db, user, session_obj, history, toolbox, started)
        try:
            async with aclosing(self.runtime.stream(context, state.thread_id, vars(state))) as events:
                async for evt in events:
                    yield evt
        except Exception:
            logging.getLogger(__name__).exception("分析运行异常 %s", state.thread_id)
            db.rollback()
            message = "本轮分析异常终止，请检查运行记录。"
            trace = AgentTrace(session_id=state.session_id, user_id=user.id, engine=state.engine,
                               model=state.model, status="runtime_error",
                               latency_ms=round((perf_counter() - started) * 1000, 2),
                               steps=[{"node": "runtime", "ok": False}])
            db.add(trace)
            db.add(AnalysisMessage(session_id=state.session_id, role="assistant", content=message))
            db.commit()
            yield {"event": "reset_text", "data": {}}
            yield {"event": "error", "data": {"status": trace.status, "message": message}}
            yield {"event": "token", "data": {"delta": message}}
            yield {"event": "trace", "data": trace.model_dump(exclude={"created_at", "steps", "user_id"}) | {"trace_id": trace.id}}
            yield {"event": "done", "data": {"session_id": state.session_id, "status": trace.status, "approval_id": None}}

    async def resume_analysis(self, db: Session, user: User, session: AnalysisSession, run: AnalysisRun) -> str:
        """Continue this question from the saved graph. Do not resubmit the user message."""
        message = db.get(AnalysisMessage, run.message_id)
        if not message or message.session_id != session.id or message.role != "user":
            raise ValueError("找不到原分析问题")
        # Only needed if the process stopped before the context node completed.
        history = list(db.exec(
            select(AnalysisMessage).where(AnalysisMessage.session_id == session.id,
                                          AnalysisMessage.created_at < message.created_at)
            .order_by(AnalysisMessage.created_at.desc()).limit(HISTORY_LIMIT)
        ).all())[::-1]
        toolbox = AnalyticsToolbox(self.engine, db, user, session.id, self.settings, self.retriever)
        toolbox.defer_writes = True
        context = RunContext(db, user, session, history, toolbox, perf_counter(), recovering=True)
        status = None
        async for event in self.runtime.stream(context, run.thread_id, None):
            if event["event"] == "done":
                status = event["data"]["status"]
        if status is None:
            raise RuntimeError("分析未能完成")
        return status

    async def resume(self, db: Session, approval: ExportApproval, thread_id: str, outcome: dict) -> str:
        sess = db.get(AnalysisSession, approval.session_id)
        user = db.get(User, approval.requester_id)
        if not sess or not user or not user.active:
            raise ValueError("原分析会话或申请人不可用")
        toolbox = AnalyticsToolbox(self.engine, db, user, sess.id, self.settings, self.retriever)
        context = RunContext(db, user, sess, [], toolbox, perf_counter())
        status = "resume_error"
        async for event in self.runtime.stream(context, thread_id, Command(resume=outcome)):
            if event["event"] == "done":
                status = event["data"]["status"]
        return status

    async def _guardrail(
        self, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter
    ) -> dict[str, Any]:
        writer({"event": "thought", "data": {"node": "guardrail", "message": "正在执行数据安全与可观测因果边界检查..."}})
        verdict = inspect_user_question(state.question)
        if verdict.kind == "allow":
            return {"guardrail_passed": True, "steps": [{"node": "guardrail", "status": "passed"}]}

        blocked = verdict.kind == "security_blocked"
        if verdict.metric_ref:
            runtime.context.toolbox._cite([verdict.metric_ref])
        updates = {
            **_tool_artifacts(runtime.context.toolbox),
            "blocked": blocked,
            "engine": "guardrail_blocked" if blocked else "boundary_clarifier",
            "steps": [{"node": "guardrail", "status": verdict.kind}],
            "final_answer": verdict.reason,
        }
        _checkpoint(runtime.context.db, replace(state, **updates), f"guardrail_{verdict.kind}", 1)
        return updates

    async def _load_context(
        self, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter
    ) -> dict[str, Any]:
        context = runtime.context
        messages = build_context_messages(SYSTEM_PROMPT, context.session, context.history, state.question)
        context.db.add(context.session)
        context.db.commit()
        writer({
            "event": "thought",
            "data": {"node": "memory", "message": f"上下文就绪（{len(messages)} 条消息，引擎：{state.engine} / {state.model}）"},
        })
        return {"messages": messages}

    @staticmethod
    def _no_data(state: GraphState) -> bool:
        return coverage(state.tool_calls) == "insufficient_evidence"

    async def _ask(self, state, writer, messages, tools, context: RunContext, error_status, *, repair_tool=None):
        # Tokens go directly to the SSE stream. A planning preamble is cleared on a tool turn.
        first = 0.0
        pieces = []
        held = ""
        markup_seen = False

        def emit(text):
            nonlocal first, held, markup_seen
            if markup_seen:
                return
            text = held + text
            held = ""
            if contains_tool_markup(text):
                markup_seen = True
                return
            bracket = text.rfind("<")
            if bracket >= 0 and any(marker.startswith(text[bracket:].casefold()) for marker in TOOL_MARKUP_PREFIXES):
                text, held = text[:bracket], text[bracket:]
            if not text:
                return
            if not pieces:
                first = round((perf_counter() - context.started) * 1000, 2)
            pieces.append(text)
            writer({"event": "token", "data": {"delta": text}})

        llm = copy(self.llm)  # on_text belongs to this one turn, including concurrent streams.
        llm.on_text = None if repair_tool or self._no_data(state) else emit
        llm.required_tool = repair_tool
        try:
            result = await llm.chat_with_tools(messages, tools)
        except Exception:
            if repair_tool:
                return {"pending_tool_calls": []}
            if context.recovering:
                # A failed continuation must leave the last successful node recoverable.
                raise
            if pieces:
                writer({"event": "reset_text", "data": {}})
            message = "云端规划失败，请检查连接或稍后重试。" if error_status == "model_error" else "汇总失败，请查看已完成的工具结果。"
            writer({"event": "error", "data": {"status": error_status, "message": message}})
            return {"error_status": error_status, "pending_tool_calls": [], "final_answer": message,
                    "steps": [*state.steps, {"node": error_status, "ok": False}]}
        updates = _usage_update(state, result)
        calls = result.tool_calls
        if calls and pieces:
            writer({"event": "reset_text", "data": {}})
        if repair_tool and (len(calls) != 1 or calls[0]["name"] != repair_tool):
            return {**updates, "pending_tool_calls": []}
        if calls and not tools:
            return {**updates, "pending_tool_calls": [], "error_status": "summary_error",
                    "final_answer": "总结阶段未返回有效正文。"}
        if calls:
            return {**updates, "pending_tool_calls": calls, "messages": [*messages, _assistant_message(result)]}
        if markup_seen or not result.content.strip() or contains_tool_markup(result.content):
            if pieces:
                writer({"event": "reset_text", "data": {}})
            return {**updates, "pending_tool_calls": [], "error_status": error_status, "final_answer": "模型未返回可用的分析正文。"}
        return {**updates, "pending_tool_calls": [], "final_answer": result.content,
                "streamed": "".join(pieces), "ttft_ms": first}

    def _available_tools(self, state):
        tools = list(self.tool_schemas)
        if state.batch_no >= MAX_BATCHES:
            tools = [t for t in tools if t["function"]["name"] != DISPATCH_TOOL]
        elif state.branch_outcomes:
            tools = [ADDITIONAL_SCHEMA if t["function"]["name"] == DISPATCH_TOOL else t for t in tools]
            tools.append(SUPPLEMENT_SCHEMA)
        if state.resumed:
            tools = [t for t in tools if t["function"]["name"] != "request_sensitive_export"]
        return tools

    async def _plan(self, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter) -> dict[str, Any]:
        step_no = state.step_no + 1
        writer({"event": "thought", "data": {"node": "planner", "message": f"第 {step_no} 步，规划后续分析。"}})
        updates = await self._ask(state, writer, state.messages, self._available_tools(state),
                                  runtime.context, "model_error")
        return {**updates, "step_no": step_no}

    async def _execute_tools(
        self, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter
    ) -> dict[str, Any]:
        messages = state.messages.copy()
        steps = state.steps.copy()
        tool_calls = state.tool_calls.copy()
        seen = state.seen_signatures.copy()
        seen.update(tool_signature(o.job.tool, o.job.arguments) for o in state.branch_outcomes)
        approval_id = state.approval_id
        step_no = state.step_no

        if len(tool_calls) + len(state.pending_tool_calls) > MAX_CALLS:
            return {"max_steps_reached": True, "step_no": MAX_STEPS, "pending_tool_calls": [],
                    "messages": messages[:-1]}
        for call in state.pending_tool_calls:
            name, arguments = call["name"], call["arguments"]
            signature = tool_signature(name, arguments)
            writer({"event": "tool_call", "data": {"step": step_no, "tool": name, "arguments": arguments}})
            started = perf_counter()
            if approval_id:
                result = {"ok": False, "error": "审批已挂起，本项未执行，恢复后再规划。"}
            elif name in (DISPATCH_TOOL, SUPPLEMENT_TOOL):
                result = {"ok": False, "error": "并行分发必须单独提交，请在下一轮单独调用。"}
            elif signature in seen:
                result = {"ok": False, "error": "完全相同的工具参数已执行过，请基于已有统计结果推进下一步或输出报告。"}
            else:
                try:
                    result = await to_thread.run_sync(runtime.context.toolbox.execute, name, arguments)
                    if result.get("ok") or not result.get("invalid_arguments"):
                        seen.add(signature)
                except Exception as exc:
                    runtime.context.db.rollback()
                    result = {"ok": False, "error": f"工具执行异常（{type(exc).__name__}）"}

            ok = result.get("ok", True)
            duration = round((perf_counter() - started) * 1000, 2)
            tool_calls.append({"tool": name, "step": step_no, "duration_ms": duration,
                               "arguments": arguments, "result": result})
            steps.append({"node": name, "step": step_no, "ok": ok, "duration_ms": duration,
                          "evidence_id": result.get("evidence_id")})
            writer({"event": "tool_result", "data": {"step": step_no, "tool": name, "ok": ok, "result": result}})
            if name == "record_hypothesis" and result.get("ok"):
                writer({"event": "hypothesis", "data": result["hypothesis"]})
            if result.get("requires_approval") and result.get("approval_id"):
                approval_id = result["approval_id"]

            # Keep evidence references ahead of potentially long SQL or preview text.
            obs = {"evidence_id": result.get("evidence_id"), **result} if "evidence_id" in result else result
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": truncate_observation(obs)})

        updates = {
            **_tool_artifacts(runtime.context.toolbox),
            "messages": messages,
            "steps": steps,
            "tool_calls": tool_calls,
            "seen_signatures": seen,
            "pending_tool_calls": [],
            "interrupted": approval_id is not None,
            "approval_id": approval_id,
            "final_answer": f"导出申请 {approval_id} 等待主管审批。" if approval_id else "",
        }
        _checkpoint(runtime.context.db, replace(state, **updates), f"step_{step_no}", step_no)
        return updates

    async def _wrap_up(self, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter) -> dict[str, Any]:
        writer({
            "event": "thought",
            "data": {"node": "wrap_up", "message": f"已达到最大自主探索步数预算（{MAX_STEPS} 步），正在基于已有证据生成最终总结报告..."},
        })
        messages = [
            *state.messages,
            {
                "role": "system",
                "content": "探索步数预算已用尽。请立即停止调用任何工具，仅基于已获取的统计结果与假设卡片输出完整、严谨的最终中文分析报告。",
            },
        ]
        return {"max_steps_reached": True, **await self._ask(
            state, writer, messages, [], runtime.context, "summary_error")}

    async def _prepare_parallel(self, state: GraphState, writer: StreamWriter) -> dict[str, Any]:
        call = state.pending_tool_calls[0]
        batch = state.batch_no + 1
        try:
            if batch > MAX_BATCHES:
                raise ValueError("并行批次预算已用尽")
            seen = {
                *state.seen_signatures,
                *(tool_signature(outcome.job.tool, outcome.job.arguments) for outcome in state.branch_outcomes),
            }
            if call["name"] == SUPPLEMENT_TOOL:
                plan = EvidencePlan.model_validate(call["arguments"])
                known = {outcome.job.branch_id for outcome in state.branch_outcomes}
                branch_ids = [task.branch_id for task in plan.tasks]
                if not set(branch_ids) <= known or len(branch_ids) != len(set(branch_ids)):
                    raise ValueError("补查只能指定已有分支，同一批每个分支至多一项")
                tasks = plan.tasks
                message = f"证据复核后补查 {'、'.join(branch_ids)}：{plan.reason}"
            else:
                schema = AdditionalPlan if state.branch_outcomes else DispatchPlan
                tasks = schema.model_validate(call["arguments"]).tasks
                offset = len({b.job.branch_id for b in state.branch_outcomes})
                branch_ids = [f"A{i}" for i in range(offset + 1, offset + 1 + len(tasks))]
                message = f"已根据问题分发 {len(tasks)} 路独立分析"

            if len(state.tool_calls) + len(tasks) * MAX_ATTEMPTS > MAX_CALLS:
                raise ValueError("工具预算不足")
            jobs = []
            for index, (branch_id, task) in enumerate(zip(branch_ids, tasks, strict=True)):
                try:
                    job = BranchJob.from_task(task, branch_id, batch, state.step_no)
                except ValidationError as exc:
                    raise ValueError(f"tasks[{index}].arguments：{validation_detail(exc)}") from exc
                signature = tool_signature(job.tool, job.arguments)
                if signature in seen:
                    raise ValueError(f"{branch_id} 的工具和参数已经用过，请调整查询以补充新证据")
                seen.add(signature)
                jobs.append(job)
        except (ValueError, TypeError) as exc:
            reason = validation_detail(exc) if isinstance(exc, ValidationError) else str(exc)[:800]
            writer({"event": "thought", "data": {"node": "prepare_parallel", "message": "分析计划未通过参数校验。",
                                                 "plan_tool": call["name"], "detail": reason}})
            observation = {"role": "tool", "tool_call_id": call["id"], "content": f"分析计划未执行：{reason}"}
            return {
                "parallel_batch": [],
                "pending_tool_calls": [],
                "plan_error": reason,
                "steps": [*state.steps, {"node": "prepare_parallel", "ok": False,
                                         "plan_tool": call["name"], "detail": reason}],
                "repair_tool": call["name"],
                "messages": [*state.messages, observation],
            }

        writer({"event": "thought", "data": {"node": "prepare_parallel", "message": message}})
        return {"parallel_batch": jobs, "batch_no": batch, "plan_error": "", "repair_tool": "", "plan_repairs": 0}

    @staticmethod
    def _dispatch_workers(state: GraphState) -> str | list[Send]:
        if state.parallel_batch:
            return [Send("analysis_worker", {"job": job}) for job in state.parallel_batch]
        return DataPilotGraph._route_repair(state)

    @staticmethod
    def _route_repair(state: GraphState) -> str:
        if (state.plan_repairs < MAX_PLAN_REPAIRS and state.step_no < MAX_STEPS
                and state.batch_no < MAX_BATCHES and len(state.tool_calls) < MAX_CALLS):
            return "repair_parallel"
        return "summarize_parallel"

    @staticmethod
    def _after_repair(state: GraphState) -> str:
        if state.pending_tool_calls:
            return "prepare_parallel"
        return DataPilotGraph._route_repair(state)

    async def _repair_parallel(self, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter) -> dict:
        attempt = state.plan_repairs + 1
        writer({"event": "thought", "data": {"node": "repair_parallel", "attempt": attempt,
                                             "message": f"模型正在修正未执行的分析计划（第 {attempt} 次）。"}})
        tool = state.repair_tool
        schemas = [schema for schema in self._available_tools(state) if schema["function"]["name"] == tool]
        if not schemas:
            return {"plan_repairs": attempt}
        prompt = ("根据上一条工具错误修正整个计划，仅返回一次结构化工具调用。保留原分析目标。"
                  "每项都必须包含 title、tool、arguments，补查还必须包含正确的 branch_id。"
                  "tool 放在任务顶层，与 arguments 同级。不要输出正文或工具协议标记。")
        updates = await self._ask(state, writer, [*state.messages, {"role": "system", "content": prompt}],
                                  schemas, runtime.context, "summary_error", repair_tool=tool)
        return {**updates, "plan_repairs": attempt, "step_no": state.step_no + 1}

    async def _analysis_worker(
        self, state: WorkerInput, runtime: Runtime[RunContext], writer: StreamWriter
    ) -> dict[str, Any]:
        context = runtime.context
        result = await self.branch_workflow.ainvoke(
            {"job": state["job"], "attempts": [], "citations": {}, "chart": {}},
            context=BranchContext(context.user, context.toolbox.session_id, writer),
        )
        return {"branch_outcomes": [
            BranchOutcome(state["job"], result["attempts"], result["citations"], result["chart"])
        ]}

    async def _query_attempt(self, state: WorkerState, runtime: Runtime[BranchContext]) -> dict[str, Any]:
        job = state["job"]
        context = runtime.context
        attempt = len(state["attempts"]) + 1
        if attempt > 1:
            await asyncio.sleep(0.2)

        def execute():
            with Session(self.engine) as db:
                toolbox = AnalyticsToolbox(self.engine, db, context.user, context.session_id, self.settings, self.retriever)
                result = toolbox.execute(job.tool, job.arguments)
                return result, toolbox.citations, toolbox.last_chart

        metadata = {
            "branch_id": job.branch_id, "title": job.title, "batch": job.batch,
            "step": job.step, "attempt": attempt,
        }
        context.emit({"event": "tool_call", "data": {**metadata, "tool": job.tool, "arguments": job.arguments}})
        started = perf_counter()
        try:
            result, citations, chart = await asyncio.to_thread(execute)
        except Exception as exc:
            result = {
                "ok": False, "error": f"分支工具执行异常（{type(exc).__name__}）",
                "retryable": is_transient_query_error(exc),
            }
            citations, chart = {}, {}
        ok = result.get("ok", True)
        will_retry = not ok and bool(result.get("retryable")) and attempt < MAX_ATTEMPTS
        metadata.update({"duration_ms": round((perf_counter() - started) * 1000, 2), "will_retry": will_retry})
        entry = {**metadata, "tool": job.tool, "arguments": job.arguments, "result": result}
        context.emit({"event": "tool_result", "data": {**metadata, "tool": job.tool, "ok": ok, "result": result}})
        return {"attempts": [*state["attempts"], entry], "citations": citations, "chart": chart}

    async def _review_evidence(
        self, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter
    ) -> dict[str, Any]:
        context = runtime.context
        latest = sorted(
            (outcome for outcome in state.branch_outcomes if outcome.job.batch == state.batch_no),
            key=lambda outcome: outcome.job.branch_id,
        )
        calls = state.tool_calls.copy()
        steps = state.steps.copy()
        for outcome in latest:
            calls.extend(outcome.attempts)
            steps.extend({
                "node": entry["tool"], "branch_id": entry["branch_id"], "batch": entry["batch"],
                "step": entry["step"], "attempt": entry["attempt"], "ok": entry["result"].get("ok", True),
                "duration_ms": entry["duration_ms"], "will_retry": entry["will_retry"],
                "evidence_id": entry["result"].get("evidence_id"),
            } for entry in outcome.attempts)
            context.toolbox.citations.update(outcome.citations)
            if outcome.job.tool in STAT_TOOLS and outcome.has_evidence:
                context.toolbox.evidence[outcome.result["evidence_id"]] = outcome.result
            if outcome.chart:
                context.toolbox.last_chart = outcome.chart

        observation = {
            "role": "tool", "tool_call_id": state.pending_tool_calls[0]["id"],
            "content": json.dumps({"branches": [outcome.observation() for outcome in latest]}, ensure_ascii=False),
        }
        messages = [*state.messages, observation]
        updates = {
            **_tool_artifacts(context.toolbox),
            "messages": messages, "tool_calls": calls, "steps": steps,
            "pending_tool_calls": [], "parallel_batch": [],
        }
        writer({
            "event": "thought",
            "data": {"node": "review_evidence", "message": f"第 {state.batch_no} 批分析已返回，正在复核实际证据。"},
        })
        exhausted = state.step_no >= MAX_STEPS or len(calls) >= MAX_CALLS
        reviewed = replace(state, **updates)
        tools = [] if exhausted else self._available_tools(reviewed)
        prompt = EVIDENCE_PROMPT if tools else "预算已用尽，仅基于实际证据总结并指出局限。"
        response = await self._ask(reviewed, writer, [*messages, {"role": "system", "content": prompt}],
                                   tools, context, "summary_error")
        _checkpoint(context.db, reviewed, f"parallel_batch_{state.batch_no}", state.step_no)
        return {**updates, **response, "max_steps_reached": exhausted,
                "step_no": state.step_no + int(not exhausted)}

    async def _summarize_parallel(self, state: GraphState, writer: StreamWriter) -> dict:
        message = "后续分析计划未通过校验，未执行对应查询。已取得的证据可在工具结果中查看。"
        writer({"event": "thought", "data": {"node": "summarize_parallel", "message": message}})
        return {"final_answer": message, "streamed": "", "ttft_ms": 0.0}

    async def _run_mock(
        self, scenario: str, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter
    ) -> dict:
        toolbox = runtime.context.toolbox
        result = await to_thread.run_sync(analyze, scenario, state.question, toolbox, writer)
        return {**result, **_tool_artifacts(toolbox)}

    async def _approval_gate(
        self, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter
    ) -> None:
        context = runtime.context
        if state.interrupted and state.approval_id:
            _checkpoint(
                context.db, state, "hitl_export_gate", len(state.steps) + 1,
                interrupted=True, approval_id=state.approval_id,
            )
            writer({
                "event": "approval_required",
                "data": {
                    "approval_id": state.approval_id,
                    "session_id": state.session_id,
                    "message": "敏感数据明细导出已挂起（HITL），等待数据安全主管（manager）批准后开放 CSV 下载。",
                },
            })

    async def _report(self, state: GraphState, runtime: Runtime[RunContext], writer: StreamWriter) -> None:
        context = runtime.context
        evidence_status = coverage(state.tool_calls)
        if state.plan_error:
            evidence_status = "partial_evidence" if any(usable(c["result"]) for c in state.tool_calls
                                                        if c["tool"] in DATA_TOOLS) else "insufficient_evidence"
        if evidence_status == "insufficient_evidence" and not state.plan_error and not state.interrupted and not state.error_status:
            state = replace(state, final_answer="未取得有效分析数据，请检查筛选条件和样本范围。")
        if state.branch_outcomes:
            by_branch: dict[str, list[BranchOutcome]] = {}
            for outcome in state.branch_outcomes:
                by_branch.setdefault(outcome.job.branch_id, []).append(outcome)
            lines = [
                f"- {branch_id} {outcomes[0].job.title}：执行 {sum(len(outcome.attempts) for outcome in outcomes)} 次，"
                f"重试 {sum(len(outcome.attempts) - 1 for outcome in outcomes)} 次，"
                f"补查 {len(outcomes) - 1} 次，最后一次{'取得证据' if outcomes[-1].has_evidence else '缺少可用证据'}。"
                for branch_id, outcomes in sorted(by_branch.items(), key=lambda pair: int(pair[0][1:]))
            ]
            answer = state.final_answer
            if evidence_status == "insufficient_evidence" and not state.plan_error and not state.interrupted and not state.error_status:
                answer = "各分支均未取得可用证据，无法得出分析结论。"
                evidence_status = "insufficient_evidence"
            elif evidence_status == "ok" and any(not outcomes[-1].has_evidence for outcomes in by_branch.values()):
                evidence_status = "partial_evidence"
            state = replace(state, final_answer=answer + "\n\n**分支执行记录**\n" + "\n".join(lines))
        if evidence_status == "partial_evidence" and not state.interrupted and not state.error_status:
            state = replace(state, final_answer=state.final_answer + "\n\n部分指标缺失或查询未完成，结论仅覆盖有效样本。")
        async for event in self._finalize(
            context.db, context.user, context.session, state, context.toolbox, context.started, evidence_status
        ):
            writer(event)

    async def _finalize(
        self,
        db: Session,
        user: User,
        session_obj: AnalysisSession,
        state: GraphState,
        toolbox: AnalyticsToolbox,
        started: float,
        evidence_status: str,
    ) -> AsyncGenerator[dict[str, Any], None]:
        citations = list(toolbox.citations.values())
        if citations:
            yield {"event": "citation", "data": {"citations": citations}}
        if toolbox.last_chart:
            yield {"event": "chart", "data": toolbox.last_chart}

        if state.streamed and not state.final_answer.startswith(state.streamed):
            yield {"event": "reset_text", "data": {}}
            state.streamed = ""
        remainder = state.final_answer[len(state.streamed):]
        if remainder:
            if not state.streamed:
                state.ttft_ms = round((perf_counter() - started) * 1000, 2)
            yield {"event": "token", "data": {"delta": remainder}}

        latency_ms = round((perf_counter() - started) * 1000, 2)
        if not state.interrupted:
            _checkpoint(db, state, "completed", len(state.steps) + 1)
        if not state.resumed:
            # Consume the run in the same transaction as the reply (or approval handoff).
            claimed = db.execute(delete(AnalysisRun).where(
                AnalysisRun.thread_id == state.thread_id, AnalysisRun.session_id == session_obj.id,
                AnalysisRun.user_id == user.id, AnalysisRun.status == "running",
            ))
            if claimed.rowcount != 1:
                raise RuntimeError("分析已结束或由其他请求接管")
            for card in toolbox.hypotheses:
                db.add(HypothesisRecord(session_id=session_obj.id, **card))
        db.add(
            AnalysisMessage(
                session_id=session_obj.id,
                role="assistant",
                content=state.final_answer,
                hypotheses=toolbox.hypotheses[state.prior_cards:],
                tool_calls=state.tool_calls[state.prior_calls:],
                citations=citations,
                chart=toolbox.last_chart,
            )
        )
        status = state.error_status or (
            "blocked" if state.blocked else
            "waiting_approval" if state.interrupted else
            "max_steps_reached" if state.max_steps_reached else evidence_status
        )
        if status == "ok" and state.tool_calls and not any(
            call["result"].get("ok") for call in state.tool_calls
        ):
            status = "tool_error"
        trace = AgentTrace(
            session_id=session_obj.id,
            user_id=user.id,
            engine=state.engine,
            model=state.model,
            prompt_tokens=state.prompt_tokens,
            completion_tokens=state.completion_tokens,
            total_tokens=state.total_tokens,
            ttft_ms=state.ttft_ms,
            latency_ms=latency_ms,
            estimated_cost_usd=state.estimated_cost_usd,
            tool_count=len(state.tool_calls) - state.prior_calls,
            hypotheses_tested=len(toolbox.hypotheses) - state.prior_cards,
            status=status,
            steps=state.steps,
        )
        db.add(trace)
        session_obj.updated_at = utcnow()
        db.add(session_obj)
        if not state.interrupted and not state.resumed:
            db.commit()
            db.refresh(trace)

        yield {
            "event": "trace",
            "data": {
                "trace_id": trace.id,
                "engine": trace.engine,
                "model": trace.model,
                "status": status,
                "tool_count": trace.tool_count,
                "hypotheses_tested": trace.hypotheses_tested,
                "total_tokens": trace.total_tokens,
                "ttft_ms": trace.ttft_ms,
                "latency_ms": trace.latency_ms,
                "estimated_cost_usd": trace.estimated_cost_usd,
            },
        }
        yield {"event": "done", "data": {"session_id": session_obj.id, "status": status, "approval_id": state.approval_id}}
