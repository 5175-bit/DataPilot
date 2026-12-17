"""可观测性 Trace 与系统状态接口。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlmodel import Session, select

from ..auth import current_user
from ..db import get_session
from ..models import AgentTrace, User

router = APIRouter(prefix="/api", tags=["traces"])


@router.get("/traces")
def list_traces(limit: int = Query(default=30, ge=1, le=100), user: User = Depends(current_user), db: Session = Depends(get_session)):
    stmt = select(AgentTrace)
    if user.role != "manager":
        stmt = stmt.where(AgentTrace.user_id == user.id)
    rows = db.exec(stmt.order_by(AgentTrace.created_at.desc()).limit(limit)).all()
    return [
        {
            "id": t.id,
            "session_id": t.session_id,
            "engine": t.engine,
            "model": t.model,
            "status": t.status,
            "tool_count": t.tool_count,
            "steps": t.steps,
            "hypotheses_tested": t.hypotheses_tested,
            "total_tokens": t.total_tokens,
            "ttft_ms": t.ttft_ms,
            "latency_ms": t.latency_ms,
            "estimated_cost_usd": t.estimated_cost_usd,
            "created_at": t.created_at.isoformat(),
        }
        for t in rows
    ]


@router.get("/system")
def system_status(request: Request, _user: User = Depends(current_user)):
    s = request.app.state.settings
    r = request.app.state.retriever
    return {
        "llm_mode": s.llm_mode,
        "llm_real_api_ready": s.llm_mode == "api" and bool(s.llm_api_key),
        "llm_model": s.llm_model if (s.llm_mode == "api" and s.llm_api_key) else "mock-datapilot-sim",
        "sql_max_rows": s.sql_max_rows,
        "database_dialect": request.app.state.engine.dialect.name,
        "rag": r.capabilities(),
    }
