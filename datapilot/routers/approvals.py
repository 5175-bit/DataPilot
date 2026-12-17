"""敏感数据明细导出审批（HITL）与安全 CSV 下载接口。"""
from __future__ import annotations

from hmac import compare_digest
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session, select

from ..agent.approvals import can_resume, claim_resume, resume_export_approval
from ..governance.exports import csv_bytes, fingerprint
from ..governance.sql_guard import validate_and_rewrite_sql
from .runtime import graph_for, session_slot
from ..auth import current_user, manager_user
from ..db import execute_readonly_sql, get_session
from ..models import AgentTrace, AnalysisMessage, ExportApproval, ExportRun, User

router = APIRouter(prefix="/api/approvals", tags=["approvals"])


class DecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approved", "rejected"]
    note: str = Field(default="", max_length=400)


@router.get("")
def list_approvals(user: User = Depends(current_user), db: Session = Depends(get_session)):
    stmt = select(ExportApproval, ExportRun).outerjoin(ExportRun, ExportRun.approval_id == ExportApproval.id)
    if user.role != "manager":
        stmt = stmt.where(ExportApproval.requester_id == user.id)
    rows = db.exec(stmt.order_by(ExportApproval.created_at.desc()).limit(50)).all()
    return [
        {
            "id": a.id,
            "session_id": a.session_id,
            "requester_id": a.requester_id,
            "purpose": a.purpose,
            "sql_query": a.sql_query,
            "row_count": a.row_count,
            "status": a.status,
            "can_resume": can_resume(run),
            "resume_status": run.resume_status if run else None,
            "verified_export": bool(run and run.digest),
            "reviewer_note": a.reviewer_note,
            "created_at": a.created_at.isoformat(),
            "decided_at": a.decided_at.isoformat() if a.decided_at else None,
        }
        for a, run in rows
    ]


@router.post("/{approval_id}/decision")
async def decide_export(
    request: Request,
    approval_id: str,
    payload: DecisionInput,
    reviewer: User = Depends(manager_user),
    db: Session = Depends(get_session),
):
    approval = db.get(ExportApproval, approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="导出审批单不存在")
    with session_slot(request, approval.session_id):
        try:
            outcome = resume_export_approval(db, approval, payload.decision, payload.note, reviewer)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        if outcome.pop("thread_id", None):
            outcome.update(await _continue_analysis(request, db, approval))
        return outcome


async def _continue_analysis(request: Request, db: Session, approval: ExportApproval) -> dict:
    try:
        run = claim_resume(db, approval.id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    # Only the committed decision may enter the graph. The retry endpoint accepts no overrides.
    decision = {"approval_id": approval.id, "status": approval.status}
    try:
        status = await graph_for(request).resume(db, approval, run.thread_id, decision)
    except Exception:
        db.rollback()
        status = "resume_error"
        run.resume_status = status
        db.add(run)
        db.add(AnalysisMessage(session_id=approval.session_id, role="assistant",
                               content=f"导出审批 {approval.id} 已处理（{approval.status}），后续分析恢复失败。"))
        db.add(AgentTrace(session_id=approval.session_id, user_id=approval.requester_id,
                          engine="langgraph", model=request.app.state.settings.llm_model, status=status,
                          steps=[{"node": "resume", "ok": False, "approval_id": approval.id}]))
        db.commit()
    return {"resume_status": status, "can_resume": can_resume(run)}


@router.post("/{approval_id}/resume")
async def retry_analysis(approval_id: str, request: Request, user: User = Depends(current_user),
                         db: Session = Depends(get_session)):
    approval = db.get(ExportApproval, approval_id)
    if approval is None or (user.role != "manager" and approval.requester_id != user.id):
        raise HTTPException(status_code=404, detail="审批单不存在或无权恢复")
    if approval.status not in {"approved", "rejected"}:
        raise HTTPException(status_code=409, detail="请等待主管作出审批决定。")
    with session_slot(request, approval.session_id):
        return await _continue_analysis(request, db, approval)


@router.get("/{approval_id}/download")
def download_approved_csv(
    approval_id: str,
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    approval = db.get(ExportApproval, approval_id)
    if approval is None or (user.role != "manager" and approval.requester_id != user.id):
        raise HTTPException(status_code=404, detail="审批单不存在或无权下载")
    if approval.status != "approved":
        raise HTTPException(status_code=409, detail="该导出申请尚未获得数据安全主管批准，禁止下载明细")

    check = validate_and_rewrite_sql(approval.sql_query, max_rows=1000, allow_pii_export=True)
    if not check.allowed:
        raise HTTPException(status_code=409, detail="查询不符合当前规则，请重新申请。")
    rows = execute_readonly_sql(request.app.state.engine, check.safe_sql)
    content = csv_bytes(rows)
    run = db.get(ExportRun, approval.id)
    if len(rows) != approval.row_count or (
        run and run.digest and not compare_digest(run.digest, fingerprint(approval.sql_query, content))
    ):
        raise HTTPException(status_code=409, detail="明细与申请时不一致，请重新申请导出。")
    return Response(
        content,
        media_type="text/csv; charset=utf-8",
        headers={"Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="datapilot-export-{approval_id}.csv"'},
    )
