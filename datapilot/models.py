"""Olist 业务表、分析会话与审批记录。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:12]
    return f"{prefix}_{raw}" if prefix else raw


# Olist 业务表

class CategoryTranslation(SQLModel, table=True):
    __tablename__ = "category_translation"
    product_category_name: str = Field(primary_key=True, max_length=100)
    product_category_name_english: str = Field(max_length=100, index=True)
    product_category_name_zh: str = Field(default="", max_length=100)


class Geolocation(SQLModel, table=True):
    __tablename__ = "geolocation"
    zip_code_prefix: str = Field(primary_key=True, max_length=16)
    geolocation_lat: float
    geolocation_lng: float
    geolocation_city: str = Field(max_length=80)
    geolocation_state: str = Field(max_length=8, index=True)


class Customer(SQLModel, table=True):
    __tablename__ = "customers"
    customer_id: str = Field(primary_key=True, max_length=64)
    customer_unique_id: str = Field(max_length=64, index=True)
    customer_zip_code_prefix: str = Field(max_length=16, index=True)
    customer_city: str = Field(max_length=80)
    customer_state: str = Field(max_length=8, index=True)


class Seller(SQLModel, table=True):
    __tablename__ = "sellers"
    seller_id: str = Field(primary_key=True, max_length=64)
    seller_zip_code_prefix: str = Field(max_length=16)
    seller_city: str = Field(max_length=80)
    seller_state: str = Field(max_length=8, index=True)


class Product(SQLModel, table=True):
    __tablename__ = "products"
    product_id: str = Field(primary_key=True, max_length=64)
    product_category_name: str = Field(
        foreign_key="category_translation.product_category_name",
        max_length=100,
        index=True,
    )
    product_name: str = Field(default="", max_length=180)
    product_weight_g: int = Field(default=500)


class Order(SQLModel, table=True):
    __tablename__ = "orders"
    order_id: str = Field(primary_key=True, max_length=64)
    customer_id: str = Field(foreign_key="customers.customer_id", max_length=64, index=True)
    order_status: str = Field(max_length=32, index=True)  # delivered | shipped | canceled | returned
    order_purchase_timestamp: datetime = Field(index=True)
    order_approved_at: Optional[datetime] = None
    order_delivered_carrier_date: Optional[datetime] = None
    order_delivered_customer_date: Optional[datetime] = None
    order_estimated_delivery_date: Optional[datetime] = None


class OrderItem(SQLModel, table=True):
    __tablename__ = "order_items"
    order_id: str = Field(foreign_key="orders.order_id", primary_key=True, max_length=64)
    order_item_id: int = Field(primary_key=True)
    product_id: str = Field(foreign_key="products.product_id", max_length=64, index=True)
    seller_id: str = Field(foreign_key="sellers.seller_id", max_length=64, index=True)
    shipping_limit_date: Optional[datetime] = None
    price: float = Field(ge=0)
    freight_value: float = Field(ge=0)


class OrderPayment(SQLModel, table=True):
    __tablename__ = "order_payments"
    order_id: str = Field(foreign_key="orders.order_id", primary_key=True, max_length=64)
    payment_sequential: int = Field(primary_key=True)
    payment_type: str = Field(max_length=32)
    payment_installments: int = Field(default=1)
    payment_value: float = Field(ge=0)


class OrderReview(SQLModel, table=True):
    __tablename__ = "order_reviews"
    review_id: str = Field(primary_key=True, max_length=64)
    order_id: str = Field(foreign_key="orders.order_id", max_length=64, index=True)
    review_score: int = Field(ge=1, le=5, index=True)
    review_comment_title: str = Field(default="", max_length=200)
    review_comment_message: str = Field(default="", max_length=2000)
    review_creation_date: Optional[datetime] = None


# 会话、审批与运行记录

class User(SQLModel, table=True):
    __tablename__ = "users"
    id: str = Field(default_factory=lambda: new_id("usr"), primary_key=True, max_length=64)
    username: str = Field(unique=True, index=True, max_length=64)
    display_name: str = Field(max_length=80)
    password_hash: str = Field(max_length=256)
    role: str = Field(default="analyst", max_length=24)  # analyst | manager
    active: bool = Field(default=True)
    created_at: datetime = Field(default_factory=utcnow)


class AnalysisSession(SQLModel, table=True):
    __tablename__ = "analysis_sessions"
    id: str = Field(default_factory=lambda: new_id("sess"), primary_key=True, max_length=64)
    user_id: str = Field(foreign_key="users.id", max_length=64, index=True)
    title: str = Field(default="新经营诊断会话", max_length=180)
    rolling_summary: str = Field(default="", max_length=4000)
    status: str = Field(default="active", max_length=32)  # active | waiting_approval
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class AnalysisMessage(SQLModel, table=True):
    __tablename__ = "analysis_messages"
    id: str = Field(default_factory=lambda: new_id("msg"), primary_key=True, max_length=64)
    session_id: str = Field(foreign_key="analysis_sessions.id", max_length=64, index=True)
    role: str = Field(max_length=24)  # user | assistant
    content: str = Field(default="", max_length=16000)
    hypotheses: list = Field(default_factory=list, sa_column=Column(JSON))
    tool_calls: list = Field(default_factory=list, sa_column=Column(JSON))
    citations: list = Field(default_factory=list, sa_column=Column(JSON))
    chart: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow, index=True)


class AnalysisRun(SQLModel, table=True):
    """Index unfinished questions by their LangGraph thread, including across restarts."""
    __tablename__ = "analysis_runs"
    thread_id: str = Field(primary_key=True, max_length=64)
    session_id: str = Field(foreign_key="analysis_sessions.id", max_length=64, index=True)
    user_id: str = Field(foreign_key="users.id", max_length=64)
    message_id: str = Field(foreign_key="analysis_messages.id", max_length=64, unique=True)
    status: str = Field(default="running", max_length=24, index=True)


class HypothesisRecord(SQLModel, table=True):
    """持久化记录 Agent 提出并检验过的每一条业务假设及统计学结论。"""
    __tablename__ = "hypothesis_records"
    id: str = Field(default_factory=lambda: new_id("hyp"), primary_key=True, max_length=64)
    session_id: str = Field(foreign_key="analysis_sessions.id", max_length=64, index=True)
    code: str = Field(max_length=16)  # H1 / H2 / H3
    statement: str = Field(max_length=500)
    verdict: str = Field(max_length=24, index=True)  # supported | refuted | inconclusive
    p_value: Optional[float] = None
    effect_summary: str = Field(default="", max_length=500)
    sql_used: str = Field(default="", max_length=4000)
    created_at: datetime = Field(default_factory=utcnow)


class ExportApproval(SQLModel, table=True):
    """敏感明细需经主管审批后才能下载。"""
    __tablename__ = "export_approvals"
    id: str = Field(default_factory=lambda: new_id("exp"), primary_key=True, max_length=64)
    session_id: str = Field(foreign_key="analysis_sessions.id", max_length=64, index=True)
    requester_id: str = Field(foreign_key="users.id", max_length=64, index=True)
    purpose: str = Field(max_length=500)
    sql_query: str = Field(max_length=4000)
    row_count: int = Field(default=0)
    status: str = Field(default="pending", max_length=24, index=True)  # pending | approved | rejected
    reviewer_id: Optional[str] = Field(default=None, max_length=64)
    reviewer_note: str = Field(default="", max_length=500)
    created_at: datetime = Field(default_factory=utcnow)
    decided_at: Optional[datetime] = None


class ExportRun(SQLModel, table=True):
    """One-to-one extension for new exports, leaving older databases readable."""
    __tablename__ = "export_runs"
    approval_id: str = Field(primary_key=True, foreign_key="export_approvals.id", max_length=64)
    thread_id: str = Field(unique=True, max_length=64)
    digest: str = Field(max_length=64)
    resume_status: str = Field(default="waiting_approval", max_length=32)
    attempts: int = Field(default=0)


class GraphCheckpoint(SQLModel, table=True):
    __tablename__ = "graph_checkpoints"
    id: str = Field(default_factory=lambda: new_id("chk"), primary_key=True, max_length=64)
    session_id: str = Field(foreign_key="analysis_sessions.id", max_length=64, index=True)
    step_index: int = Field(default=0)
    node_name: str = Field(max_length=64)
    state_json: dict = Field(default_factory=dict, sa_column=Column(JSON))
    interrupted: bool = Field(default=False, index=True)
    approval_id: Optional[str] = Field(default=None, max_length=64, index=True)
    created_at: datetime = Field(default_factory=utcnow)


class AgentTrace(SQLModel, table=True):
    __tablename__ = "agent_traces"
    id: str = Field(default_factory=lambda: new_id("trc"), primary_key=True, max_length=64)
    session_id: str = Field(max_length=64, index=True)
    user_id: str = Field(max_length=64, index=True)
    engine: str = Field(max_length=32)  # cloud_api_agent | mock_simulator | guardrail_blocked
    model: str = Field(max_length=100)
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    ttft_ms: float = Field(default=0.0)
    latency_ms: float = Field(default=0.0)
    estimated_cost_usd: float = Field(default=0.0)
    tool_count: int = Field(default=0)
    hypotheses_tested: int = Field(default=0)
    status: str = Field(default="ok", max_length=32)
    steps: list = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow, index=True)
