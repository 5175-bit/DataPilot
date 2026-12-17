"""假设驱动诊断对话与 SSE 实时流推送接口。"""
from __future__ import annotations

import json
import logging
from contextlib import aclosing

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import update
from sqlmodel import Session, select

from .runtime import graph_for, session_slot
from ..auth import current_user
from ..db import get_session
from ..models import AnalysisMessage, AnalysisRun, AnalysisSession, GraphCheckpoint, HypothesisRecord, User

router = APIRouter(prefix="/api", tags=["chat"])


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=64)

    @field_validator("message")
    @classmethod
    def strip_msg(cls, v: str) -> str:
        c = v.strip()
        if not c:
            raise ValueError("请输入需要诊断的经营问题")
        return c


def _get_or_create_session(db: Session, user: User, session_id: str | None) -> AnalysisSession:
    if session_id:
        s = db.get(AnalysisSession, session_id)
        if s is None or (user.role != "manager" and s.user_id != user.id):
            raise HTTPException(status_code=404, detail="诊断会话不存在或无权访问")
        return s
    s = AnalysisSession(user_id=user.id)
    db.add(s)
    db.commit()
    db.refresh(s)
    return s


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


async def chat_session(
    payload: ChatInput, request: Request,
    user: User = Depends(current_user), db: Session = Depends(get_session),
):
    session = _get_or_create_session(db, user, payload.session_id)
    with session_slot(request, session.id):
        yield session


@router.post("/chat/stream")
async def chat_stream(
    payload: ChatInput,
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    sess: AnalysisSession = Depends(chat_session),
):
    graph = graph_for(request)

    async def gen():
        yield _sse("session", {"session_id": sess.id, "title": sess.title})
        async with aclosing(graph.run_stream(db, user, sess, payload.message)) as events:
            async for evt in events:
                yield _sse(evt["event"], evt["data"])

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})


@router.post("/chat")
async def chat_json(
    payload: ChatInput,
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
    sess: AnalysisSession = Depends(chat_session),
):
    graph = graph_for(request)
    tokens: list[str] = []
    hypotheses: list[dict] = []
    tools: list[dict] = []
    citations: list[dict] = []
    chart: dict = {}
    trace: dict = {}
    approval_id: str | None = None
    status = "ok"

    async for evt in graph.run_stream(db, user, sess, payload.message):
        et, d = evt["event"], evt["data"]
        if et == "token":
            tokens.append(d["delta"])
        elif et == "reset_text":
            tokens.clear()
        elif et == "hypothesis":
            hypotheses.append(d)
        elif et == "tool_result":
            tools.append(d)
        elif et == "citation":
            citations = d.get("citations", [])
        elif et == "chart":
            chart = d
        elif et == "approval_required":
            approval_id = d.get("approval_id")
        elif et == "trace":
            trace = d
        elif et == "done":
            status = d.get("status", "ok")

    return {
        "session_id": sess.id,
        "status": status,
        "approval_id": approval_id,
        "answer": "".join(tokens),
        "hypotheses": hypotheses,
        "tool_calls": tools,
        "citations": citations,
        "chart": chart,
        "trace": trace,
    }


@router.get("/sessions")
def list_sessions(limit: int = Query(default=20, ge=1, le=50), user: User = Depends(current_user), db: Session = Depends(get_session)):
    rows = db.exec(select(AnalysisSession).where(AnalysisSession.user_id == user.id).order_by(AnalysisSession.updated_at.desc()).limit(limit)).all()
    resumable = set(db.exec(select(AnalysisRun.session_id).where(
        AnalysisRun.user_id == user.id, AnalysisRun.status == "resumable",
        AnalysisRun.session_id.in_([s.id for s in rows]),
    )).all())
    return [{"id": s.id, "title": s.title, "status": s.status, "updated_at": s.updated_at.isoformat(),
             "can_resume": s.id in resumable} for s in rows]


@router.post("/sessions/{session_id}/runs/{thread_id}/resume")
async def resume_analysis(session_id: str, thread_id: str, request: Request,
                          user: User = Depends(current_user), db: Session = Depends(get_session)):
    session = db.get(AnalysisSession, session_id)
    if not session or (session.user_id != user.id and user.role != "manager"):
        raise HTTPException(status_code=404, detail="会话不存在或无权访问")
    with session_slot(request, session_id):
        claimed = db.execute(
            update(AnalysisRun).where(
                AnalysisRun.thread_id == thread_id, AnalysisRun.session_id == session_id,
                AnalysisRun.user_id == user.id, AnalysisRun.status == "resumable",
            ).values(status="running")
        )
        if claimed.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="当前没有可继续的分析，请刷新诊断历史。")
        db.commit()
        run = db.get(AnalysisRun, thread_id)
        try:
            status = await graph_for(request).resume_analysis(db, user, session, run)
        except Exception as exc:
            logging.getLogger(__name__).exception("分析续跑失败 %s", thread_id)
            db.rollback()
            db.execute(update(AnalysisRun).where(
                AnalysisRun.thread_id == thread_id, AnalysisRun.status == "running",
            ).values(status="resumable"))
            db.commit()
            raise HTTPException(status_code=409, detail="续跑未完成，请刷新会话查看断点状态。") from exc
    return {"session_id": session_id, "status": status}


@router.get("/sessions/{session_id}")
def get_session_detail(session_id: str, user: User = Depends(current_user), db: Session = Depends(get_session)):
    sess = db.get(AnalysisSession, session_id)
    if sess is None or (user.role != "manager" and sess.user_id != user.id):
        raise HTTPException(status_code=404, detail="会话不存在或无权访问")
    msgs = db.exec(select(AnalysisMessage).where(AnalysisMessage.session_id == session_id).order_by(AnalysisMessage.created_at)).all()
    runs = {run.message_id: run for run in db.exec(select(AnalysisRun).where(
        AnalysisRun.session_id == session_id, AnalysisRun.user_id == user.id,
    )).all()}
    hyps = db.exec(select(HypothesisRecord).where(HypothesisRecord.session_id == session_id).order_by(HypothesisRecord.created_at)).all()
    cps = db.exec(select(GraphCheckpoint).where(GraphCheckpoint.session_id == session_id).order_by(GraphCheckpoint.created_at)).all()
    links = {card["id"]: card.get("evidence_id") for msg in msgs for card in msg.hypotheses if "id" in card}
    return {
        "session": {"id": sess.id, "title": sess.title, "status": sess.status},
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "resume_thread_id": runs[m.id].thread_id if m.id in runs and runs[m.id].status == "resumable" else None,
                "hypotheses": m.hypotheses,
                "tool_calls": m.tool_calls,
                "citations": m.citations,
                "chart": m.chart,
            }
            for m in msgs
        ],
        "hypotheses": [{"evidence_id": links.get(h.id), "code": h.code, "statement": h.statement, "verdict": h.verdict, "p_value": h.p_value, "effect_summary": h.effect_summary} for h in hyps],
        "checkpoints": [{"id": c.id, "node_name": c.node_name, "interrupted": c.interrupted, "approval_id": c.approval_id} for c in cps],
    }
