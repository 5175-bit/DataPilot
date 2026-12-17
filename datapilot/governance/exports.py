"""Keep an approval bound to the actual export, without storing a second copy of personal data."""
from __future__ import annotations

import csv
from hashlib import sha256
from io import StringIO

from sqlalchemy import update
from sqlmodel import Session

from ..models import AnalysisSession, ExportApproval, ExportRun


def _cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def csv_bytes(rows: list[dict]) -> bytes:
    buf = StringIO(newline="")
    writer = csv.writer(buf)
    if rows:
        columns = list(rows[0])
        writer.writerow([_cell(key) for key in columns])
        writer.writerows([_cell(row[key]) for key in columns] for row in rows)
    return buf.getvalue().encode("utf-8-sig")


def fingerprint(sql: str, content: bytes) -> str:
    return sha256(sql.encode("utf-8") + b"\x00" + content).hexdigest()


def publish_export(db: Session, approval: ExportApproval, digest: str, thread_id: str) -> None:
    """Reserve the business session only after the graph interrupt is durable."""
    with db.no_autoflush:
        reserved = db.execute(
            update(AnalysisSession)
            .where(AnalysisSession.id == approval.session_id, AnalysisSession.status == "active")
            .values(status="waiting_approval")
        )
    if reserved.rowcount != 1:
        raise ValueError("该会话已有申请等待审批。")
    db.add(approval)
    db.flush()
    db.add(ExportRun(approval_id=approval.id, digest=digest, thread_id=thread_id))
    db.commit()
