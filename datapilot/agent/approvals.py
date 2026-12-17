"""Persist a supervisor decision independently from the optional analysis continuation."""
from __future__ import annotations

from typing import Any

from sqlalchemy import update
from sqlmodel import Session, select

from ..models import AnalysisMessage, AnalysisSession, ExportApproval, ExportRun, GraphCheckpoint, User, utcnow
from .tools import apply_export_decision

MAX_RESUME_ATTEMPTS = 3
RETRYABLE = {"queued", "model_error", "summary_error", "resume_error"}


def can_resume(run: ExportRun | None) -> bool:
    return bool(run and run.resume_status in RETRYABLE and run.attempts < MAX_RESUME_ATTEMPTS)


def claim_resume(db: Session, approval_id: str) -> ExportRun:
    run = db.get(ExportRun, approval_id)
    if not can_resume(run):
        raise ValueError("当前没有可重试的分析，或重试次数已用尽。")
    claimed = db.execute(
        update(ExportRun).where(ExportRun.approval_id == approval_id,
                                ExportRun.resume_status.in_(RETRYABLE), ExportRun.attempts == run.attempts)
        .values(attempts=ExportRun.attempts + 1, resume_status="running")
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise ValueError("已有请求在恢复该分析。")
    db.commit()
    db.refresh(run)
    return run


def resume_export_approval(
    db: Session,
    approval: ExportApproval,
    decision: str,
    note: str,
    reviewer: User,
) -> dict[str, Any]:
    try:
        outcome = apply_export_decision(db, approval, decision, note, reviewer, commit=False)
        sess = db.get(AnalysisSession, approval.session_id)
        if sess:
            sess.status = "active"
            sess.updated_at = utcnow()
            db.add(sess)
            checkpoint = db.exec(select(GraphCheckpoint).where(
                GraphCheckpoint.approval_id == approval.id, GraphCheckpoint.interrupted.is_(True)
            )).first()
            thread = checkpoint.state_json.get("thread_id") if checkpoint else None
            if thread:
                run = db.get(ExportRun, approval.id)
                if run is None:
                    run = ExportRun(approval_id=approval.id, thread_id=thread, digest="")
                run.resume_status = "queued"
                db.add(run)
                outcome["thread_id"] = thread
            else:
                label = "批准" if decision == "approved" else "驳回"
                db.add(AnalysisMessage(session_id=sess.id, role="assistant",
                                       content=f"主管已{label}导出申请 {approval.id}。"))
        db.add(
            GraphCheckpoint(
                session_id=approval.session_id,
                step_index=99,
                node_name=f"export_{decision}",
                interrupted=False,
                approval_id=approval.id,
                state_json=outcome,
            )
        )
        db.commit()
        db.refresh(approval)
    except Exception:
        db.rollback()
        raise
    return outcome
