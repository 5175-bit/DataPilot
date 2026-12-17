"""数仓概览、只读 SQL 预览和查询计划。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlmodel import Session

from ..agent.tools import AnalyticsToolbox
from ..auth import current_user
from ..db import execute_readonly_sql, get_session
from ..governance.sql_guard import validate_and_rewrite_sql
from ..models import User

router = APIRouter(prefix="/api", tags=["schema_and_sql"])


class SQLPlaygroundInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sql: str = Field(min_length=1, max_length=4000)
    include_explain: bool = Field(default=True)


@router.get("/schema")
def get_schema_overview(
    request: Request,
    user: User = Depends(current_user),
    db: Session = Depends(get_session),
):
    engine = request.app.state.engine
    toolbox = AnalyticsToolbox(engine, db, user, "schema_view", request.app.state.settings, request.app.state.retriever)
    tables_info = toolbox.execute("inspect_schema", {})["tables"]

    with engine.connect() as conn:
        order_kpi = dict(
            conn.execute(
                text(
                    """
                    SELECT
                      COUNT(*) AS total_orders,
                      SUM(CASE WHEN order_delivered_customer_date IS NOT NULL
                                AND order_estimated_delivery_date IS NOT NULL
                                AND order_delivered_customer_date > order_estimated_delivery_date THEN 1 ELSE 0 END) AS late_orders,
                      SUM(CASE WHEN order_delivered_customer_date IS NOT NULL
                                AND order_estimated_delivery_date IS NOT NULL THEN 1 ELSE 0 END) AS delivered_orders,
                      SUM(CASE WHEN order_status = 'canceled' THEN 1 ELSE 0 END) AS canceled_orders
                    FROM orders
                    """
                )
            ).mappings().one()
        )
        valid_gmv = conn.execute(
            text(
                """
                SELECT COALESCE(SUM(oi.price + oi.freight_value), 0)
                FROM orders o
                INNER JOIN order_items oi ON o.order_id = oi.order_id
                WHERE o.order_status IN ('delivered', 'shipped')
                """
            )
        ).scalar_one()
        avg_score = conn.execute(text("SELECT AVG(review_score) FROM order_reviews")).scalar_one()

        total_orders = int(order_kpi["total_orders"] or 0)
        delivered_orders = int(order_kpi["delivered_orders"] or 0)
        late_orders = int(order_kpi["late_orders"] or 0)
        canceled_orders = int(order_kpi["canceled_orders"] or 0)

        kpi = {
            "valid_gmv": round(float(valid_gmv or 0.0), 2),
            "total_orders": total_orders,
            "late_rate_pct": round(100.0 * late_orders / delivered_orders, 2) if delivered_orders > 0 else 0.0,
            "cancel_rate_pct": round(100.0 * canceled_orders / total_orders, 2) if total_orders > 0 else 0.0,
            "avg_review_score": round(float(avg_score or 0.0), 2),
        }

    return {"kpis": kpi, "tables": tables_info}


@router.post("/sql/preview")
def sql_playground_preview(
    payload: SQLPlaygroundInput,
    request: Request,
    _user: User = Depends(current_user),
):
    """执行只读查询，可选返回 SQLite 查询计划。"""
    settings = request.app.state.settings
    engine = request.app.state.engine
    guard = validate_and_rewrite_sql(payload.sql, max_rows=settings.sql_max_rows, allow_pii_export=False)
    if not guard.allowed:
        return {"allowed": False, "reason": guard.reason}

    try:
        rows = execute_readonly_sql(engine, guard.safe_sql)
    except Exception as exc:
        return {"allowed": True, "safe_sql": guard.safe_sql, "execution_error": str(exc)}

    explain_plan: list[str] = []
    if payload.include_explain and engine.dialect.name == "sqlite":
        with engine.connect() as conn:
            plan_rows = conn.execute(text(f"EXPLAIN QUERY PLAN {guard.safe_sql}")).fetchall()
            explain_plan = [str(tuple(r)) for r in plan_rows]

    return {
        "allowed": True,
        "safe_sql": guard.safe_sql,
        "tables_used": guard.tables_used,
        "limit_applied": guard.limit_applied,
        "explain_plan": explain_plan,
        "row_count": len(rows),
        "columns": list(rows[0].keys()) if rows else [],
        "rows": rows,
    }
