"""Compiled graph lifecycle, checkpoint retention and database publication."""
from __future__ import annotations

from contextlib import aclosing, asynccontextmanager
import logging
from typing import TYPE_CHECKING

import aiosqlite
from anyio import CancelScope, to_thread
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.types import Command
from sqlmodel import Session, select

from ..governance.exports import publish_export
from ..models import AnalysisRun, ExportRun
from .evidence import STAT_TOOLS
from .parallel import BranchJob, BranchOutcome

if TYPE_CHECKING:
    from .graph import RunContext


class WorkflowRuntime:
    def __init__(self, workflow, engine, settings):
        self.workflow = workflow
        self.engine = engine
        self.settings = settings
        self._shared = None

    @asynccontextmanager
    async def open(self):
        """Reuse a compiled graph and its async saver for one FastAPI lifespan."""
        async with self._compiled() as resources:
            self._shared = resources
            try:
                yield self
            finally:
                self._shared = None

    async def restore_pending_retries(self) -> None:
        """Single-instance startup. Discover checkpoints without running any nodes."""
        with Session(self.engine) as db:
            graph = self._shared[0]
            ordinary = db.exec(select(AnalysisRun)).all()
            for run in ordinary:
                await self._mark_interrupted(graph, run)
            runs = db.exec(select(ExportRun).where(ExportRun.resume_status == "running")).all()
            for run in runs:
                state = await self._shared[0].aget_state({"configurable": {"thread_id": run.thread_id}})
                waiting = any(item.value.get("approval_id") == run.approval_id for item in state.interrupts)
                run.resume_status = "resume_error" if waiting else "interrupted"
                db.add(run)
            if runs or ordinary:
                db.commit()

    @staticmethod
    async def _ordinary_snapshot(graph, run: AnalysisRun):
        snapshot = await graph.aget_state({"configurable": {"thread_id": run.thread_id}})
        values = snapshot.values
        # A super-step may already have all its writes but not its next checkpoint.
        # LangGraph will apply those writes when invoked with None.
        if (not (snapshot.next or snapshot.tasks) or snapshot.interrupts
                or values.get("session_id") != run.session_id
                or values.get("thread_id") != run.thread_id
                or values.get("interrupted") or values.get("resumed")):
            return None
        return snapshot

    async def _mark_interrupted(self, graph, run: AnalysisRun) -> None:
        try:
            snapshot = await self._ordinary_snapshot(graph, run)
        except Exception:
            logging.getLogger(__name__).exception("无法读取分析检查点 %s", run.thread_id)
            snapshot = None
        run.status = "resumable" if snapshot else "unavailable"

    @staticmethod
    def _restore_tools(toolbox, values: dict) -> None:
        toolbox._cite(values.get("citation_ids", []))
        toolbox.last_chart = values.get("last_chart", {})
        for entry in values.get("tool_calls", []):
            result = entry["result"]
            if entry["tool"] in STAT_TOOLS and result.get("evidence_id"):
                toolbox.evidence[result["evidence_id"]] = result
            if result.get("hypothesis"):
                toolbox.hypotheses.append(result["hypothesis"])
            if result.get("hits") and "citation_ids" not in values:
                toolbox._cite([h["id"] for h in result["hits"]])

    @asynccontextmanager
    async def _compiled(self):
        if self._shared is not None:
            yield self._shared
            return
        database = self.engine.url.database
        path = (database + ".checkpoints.db" if self.engine.dialect.name == "sqlite" and database
                and database != ":memory:" else str(self.settings.data_dir / "checkpoints.db"))
        async with aiosqlite.connect(path, timeout=30) as connection:
            saver = AsyncSqliteSaver(connection, serde=JsonPlusSerializer(
                allowed_msgpack_modules=[BranchJob, BranchOutcome]))
            await saver.setup()
            yield self.workflow.compile(checkpointer=saver), saver

    async def stream(self, context: RunContext, thread_id: str, inputs):
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 64}
        async with self._compiled() as (graph, saver):
            resuming = isinstance(inputs, Command)
            keep = True
            finished = False
            try:
                if resuming:
                    snapshot = await graph.aget_state(config)
                    if (not snapshot.interrupts or snapshot.values.get("session_id") != context.session.id
                            or snapshot.interrupts[0].value.get("approval_id") != inputs.resume["approval_id"]):
                        raise ValueError("找不到当前会话的待恢复分析")
                    context.toolbox.export_decided = True
                    self._restore_tools(context.toolbox, snapshot.values)
                elif inputs is None:
                    run = context.db.get(AnalysisRun, thread_id)
                    if (not run or run.status != "running" or run.session_id != context.session.id
                            or run.user_id != context.user.id):
                        raise ValueError("分析记录与当前用户或会话不匹配")
                    snapshot = await self._ordinary_snapshot(graph, run)
                    if not snapshot:
                        raise ValueError("当前分析没有有效的断点")
                    self._restore_tools(context.toolbox, snapshot.values)
                finish = []
                async with aclosing(graph.astream(inputs, config, context=context, stream_mode="custom",
                                                   durability="sync", version="v2")) as events:
                    async for event in events:
                        data = event["data"]
                        if data["event"] in {"approval_required", "done"}:
                            finish.append(data)
                        else:
                            yield data
                if not any(evt["event"] == "done" for evt in finish):
                    raise RuntimeError("分析未返回结束状态")
                pending = any(evt["event"] == "approval_required" for evt in finish)
                paused = False
                if pending or resuming:
                    snapshot = await graph.aget_state(config)
                    paused = bool(snapshot.interrupts)
                if pending:
                    staged = context.toolbox.staged_export
                    if not paused or not staged or staged[0].id != snapshot.interrupts[0].value["approval_id"]:
                        context.db.rollback()
                        raise RuntimeError("审批状态未能持久化")
                    await to_thread.run_sync(publish_export, context.db, *staged, thread_id)
                if resuming:
                    run = context.db.get(ExportRun, inputs.resume["approval_id"])
                    if run:
                        run.resume_status = next(d["data"]["status"] for d in finish if d["event"] == "done")
                        context.db.add(run)
                    context.db.commit()
                keep = paused
                finished = True
                for data in finish:
                    yield data
            finally:
                if not finished and not resuming:
                    with CancelScope(shield=True):
                        context.db.rollback()
                        run = context.db.get(AnalysisRun, thread_id)
                        if run:
                            await self._mark_interrupted(graph, run)
                            context.db.commit()
                        else:
                            # The report may already have committed when the SSE client left.
                            keep = context.toolbox.staged_export is not None
                if not keep:
                    with CancelScope(shield=True):
                        try:
                            await saver.adelete_thread(thread_id)
                        except Exception:
                            logging.getLogger(__name__).exception("检查点清理失败 %s", thread_id)
