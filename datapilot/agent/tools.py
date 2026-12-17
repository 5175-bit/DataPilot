"""分析工具的参数定义、执行与证据记录。"""
from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text, update
from sqlmodel import Session, select

from ..db import execute_readonly_sql, is_transient_query_error
from ..governance.exports import csv_bytes, fingerprint
from ..governance.sql_guard import ALLOWED_TABLES, validate_and_rewrite_sql
from ..governance.stats_sandbox import (
    pareto_breakdown,
    pearson_correlation,
    profile_numeric_column,
    welch_ttest,
)
from ..governance.payment_reviews import payment_bad_review_rates
from ..models import ExportApproval, HypothesisRecord, User, new_id, utcnow
from ..rag.retriever import MetricRetriever
from ..settings import Settings
from .evidence import DATA_TOOLS, STAT_TOOLS, evaluate, usable

MAX_SAMPLE_ROWS = 5000


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InspectSchemaArgs(ToolArgs):
    pass


class SearchMetricArgs(ToolArgs):
    query: str = Field(min_length=2, max_length=300, description="指标口径或数据治理规则检索词")
    domain: str | None = Field(default=None, description="可选领域过滤：transaction / experience / logistics / methodology / governance")
    k: int = Field(default=3, ge=1, le=6)


class RunGovernedSQLArgs(ToolArgs):
    purpose: str = Field(min_length=2, max_length=200, description="本条 SQL 的分析目的说明")
    sql: str = Field(min_length=10, max_length=3000, description="单条只读 SELECT 查询语句")


class WelchTTestArgs(ToolArgs):
    sql: str = Field(min_length=10, max_length=3000, description="返回分组列与数值列的只读 SELECT")
    group_col: str = Field(min_length=1, max_length=80, description="分组列名，例如 is_late")
    value_col: str = Field(min_length=1, max_length=80, description="待检验连续数值列名，例如 review_score")
    group_a_value: str = Field(description="实验组/异常组取值（字符串匹配），例如 '1' 或 '延迟签收'")
    group_b_value: str = Field(description="对照组/正常组取值（字符串匹配），例如 '0' 或 '按时签收'")


class CorrelationOrParetoArgs(ToolArgs):
    mode: Literal["correlation", "pareto"]
    sql: str = Field(min_length=10, max_length=3000)
    col_x: str = Field(min_length=1, max_length=80, description="相关分析的自变量列名，或帕累托分析的分组列名")
    col_y: str = Field(min_length=1, max_length=80, description="相关分析的因变量列名，或帕累托分析的数值列名")


class DataQualityProfileArgs(ToolArgs):
    sql: str = Field(min_length=10, max_length=3000, description="返回待体检数值列的只读 SELECT 查询")
    value_col: str = Field(min_length=1, max_length=80, description="待体检的连续数值列名，例如 price 或 freight_value")
    iqr_multiplier: float = Field(default=1.5, ge=1.0, le=5.0, description="IQR 异常值判定倍数，默认 1.5")


class PaymentBadReviewArgs(ToolArgs):
    mode: Literal["describe", "test"] = Field(
        default="test", description="describe 只算各方式差评率，test 同时做订单级差评率检验"
    )


class RecordHypothesisArgs(ToolArgs):
    code: str = Field(pattern=r"^[Hh][1-9][0-9]{0,3}$", description="假设编号，如 H1 / H2 / H3")
    evidence_id: str = Field(description="当前分析中统计工具实际返回的 evidence_id")
    direction: Literal["higher", "lower", "different", "pareto80"] = Field(
        description="预期方向。higher 表示 A 组更高或正相关，lower 表示更低或负相关，different 表示只检验差异或关联，pareto80 表示二八标准"
    )


class RequestSensitiveExportArgs(ToolArgs):
    purpose: str = Field(min_length=4, max_length=400, description="申请导出底层敏感明细的业务用途")
    sql_query: str = Field(min_length=10, max_length=3000, description="待导出的只读明细 SELECT 语句")


TOOL_SPECS: dict[str, tuple[str, type[BaseModel]]] = {
    "inspect_schema": ("查看授权分析的 Olist 9 张业务表结构、主外键关系与实时行数。", InspectSchemaArgs),
    "search_metric_dictionary": ("使用 Hybrid+Rerank 检索企业统一指标口径字典与数据边界规范，返回 [MET-xxx] 依据。", SearchMetricArgs),
    "run_governed_sql": ("通过 SQLGlot AST 白名单与数据库只读模式安全执行聚合/分组 SELECT 查询。", RunGovernedSQLArgs),
    "run_welch_ttest": ("对 SQL 查询产出的两组样本执行不等方差双样本 Welch t 检验，输出均值差、t 值、p 值与 Cohen's d。", WelchTTestArgs),
    "run_correlation_or_pareto": ("对 SQL 查询结果执行 Pearson 相关性检验（输出 r 与 p 值）或帕累托二八贡献度拆解。", CorrelationOrParetoArgs),
    "run_data_quality_profile": ("对 SQL 查询出的数值列执行缺失率、分位数（中位数/Q1/Q3）与 IQR 异常值体检，排查偏态与极值干扰。", DataQualityProfileArgs),
    "payment_bad_review_rates": (
        "按已评价且有支付记录的订单去重。比较使用每种支付方式的订单，与完全未使用该方式的订单，"
        "计算 1–2 星差评率。test 模式返回双侧 Fisher 精确检验和 Holm 校正，组合支付在同一比较中只能进一组。",
        PaymentBadReviewArgs,
    ),
    "record_hypothesis": ("引用统计工具的 evidence_id 并指定假设方向，系统按真实结果判定并记录。", RecordHypothesisArgs),
    "request_sensitive_export": ("当用户确需导出含客户标识/底层订单明细 CSV 时，提交导出审批单并触发数据主管 HITL 人工审批暂停。", RequestSensitiveExportArgs),
}


def openai_tool_schemas() -> list[dict[str, Any]]:
    out = []
    for name, (desc, cls) in TOOL_SPECS.items():
        schema = cls.model_json_schema()
        schema.pop("title", None)
        out.append({"type": "function", "function": {"name": name, "description": desc, "parameters": schema}})
    return out


SCHEMA_GUIDE = [
    {"table": "orders", "pk": "order_id", "fks": ["customer_id -> customers.customer_id"], "cols": "order_id, customer_id, order_status, order_purchase_timestamp, order_delivered_customer_date, order_estimated_delivery_date"},
    {"table": "order_items", "pk": "(order_id, order_item_id)", "fks": ["order_id -> orders", "product_id -> products", "seller_id -> sellers"], "cols": "order_id, order_item_id, product_id, seller_id, price, freight_value"},
    {"table": "order_payments", "pk": "(order_id, payment_sequential)", "fks": ["order_id -> orders"], "cols": "order_id, payment_sequential, payment_type, payment_installments, payment_value"},
    {"table": "order_reviews", "pk": "review_id", "fks": ["order_id -> orders"], "cols": "review_id, order_id, review_score (1..5), review_comment_title, review_comment_message"},
    {"table": "customers", "pk": "customer_id", "fks": [], "cols": "customer_id, customer_unique_id [PII], customer_zip_code_prefix [PII], customer_city, customer_state"},
    {"table": "sellers", "pk": "seller_id", "fks": [], "cols": "seller_id, seller_city, seller_state"},
    {"table": "products", "pk": "product_id", "fks": ["product_category_name -> category_translation"], "cols": "product_id, product_category_name, product_name, product_weight_g"},
    {"table": "category_translation", "pk": "product_category_name", "fks": [], "cols": "product_category_name, product_category_name_english, product_category_name_zh"},
    {"table": "geolocation", "pk": "zip_code_prefix", "fks": [], "cols": "zip_code_prefix, geolocation_lat, geolocation_lng, geolocation_city, geolocation_state"},
]


class AnalyticsToolbox:
    def __init__(self, engine, db: Session, user: User, session_id: str, settings: Settings, retriever: MetricRetriever):
        self.engine = engine
        self.db = db
        self.user = user
        self.session_id = session_id
        self.settings = settings
        self.retriever = retriever
        self.citations: dict[str, dict] = {}
        self.hypotheses: list[dict] = []
        self.last_chart: dict = {}
        self.evidence: dict[str, dict] = {}
        self.export_decided = False
        self.defer_writes = False
        self.staged_export: tuple[ExportApproval, str] | None = None

    def execute(self, name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
        if name not in TOOL_SPECS:
            return {"ok": False, "error": f"未知工具: {name}"}
        _, cls = TOOL_SPECS[name]
        try:
            args = cls.model_validate(raw_args or {})
        except Exception as exc:
            return {"ok": False, "invalid_arguments": True, "error": f"工具参数校验失败: {exc}"}
        result = getattr(self, f"_tool_{name}")(args)
        if name in DATA_TOOLS and result.get("ok"):
            try:
                json.dumps(result, allow_nan=False, default=str)
            except ValueError:
                self.last_chart = {}
                return {"ok": False, "error": "工具返回非有限数值，不能作为证据。"}
            result["has_evidence"] = usable(result)
            if result["has_evidence"]:
                result["evidence_id"] = new_id("ev")
                if name in STAT_TOOLS:
                    self.evidence[result["evidence_id"]] = result
            else:
                result["warning"] = "缺少有效样本或完整指标，请检查查询条件、空值与样本范围。"
        return result

    def _cite(self, ids: list[str]) -> None:
        cmap = {c["id"]: c for c in self.retriever.list_chunks()}
        for mid in ids:
            if mid in cmap:
                c = cmap[mid]
                self.citations[mid] = {"id": c["id"], "title": c["title"], "domain": c["domain"], "text": c["text"]}

    def _tool_inspect_schema(self, _args: InspectSchemaArgs) -> dict[str, Any]:
        counts = {}
        with self.engine.connect() as conn:
            for tname in sorted(ALLOWED_TABLES):
                counts[tname] = int(conn.execute(text(f"SELECT COUNT(*) FROM {tname}")).scalar_one())
        return {"ok": True, "tables": [{**item, "rows": counts.get(item["table"], 0)} for item in SCHEMA_GUIDE]}

    def _tool_search_metric_dictionary(self, args: SearchMetricArgs) -> dict[str, Any]:
        hits = self.retriever.search(args.query, k=args.k, method="rerank", domain=args.domain)
        for h in hits:
            self.citations[h["id"]] = {"id": h["id"], "title": h["title"], "domain": h["domain"], "text": h["text"]}
        return {
            "ok": True,
            "method": "hybrid_rerank",
            "hits": [{"id": h["id"], "title": h["title"], "domain": h["domain"], "score": h["score"], "text": h["text"]} for h in hits],
        }

    def _tool_run_governed_sql(self, args: RunGovernedSQLArgs) -> dict[str, Any]:
        guard = validate_and_rewrite_sql(args.sql, max_rows=self.settings.sql_max_rows, allow_pii_export=False)
        if not guard.allowed:
            self._cite(["MET-011", "MET-012"])
            return {"ok": False, "blocked_by_ast_guard": True, "error": guard.reason}
        try:
            rows = execute_readonly_sql(self.engine, guard.safe_sql)
        except Exception as exc:
            return {"ok": False, "error": f"只读 SQL 执行报错: {exc}", "sql": guard.safe_sql,
                    "retryable": is_transient_query_error(exc)}
        cols = list(rows[0].keys()) if rows else []
        if len(cols) >= 2 and isinstance(rows[0][cols[1]], (int, float)):
            self.last_chart = {
                "title": args.purpose,
                "x": cols[0],
                "y": cols[1],
                "rows": rows[:10],
            }
        return {
            "ok": True,
            "purpose": args.purpose,
            "safe_sql": guard.safe_sql,
            "tables_used": guard.tables_used,
            "row_count": len(rows),
            "columns": cols,
            "rows_preview": rows[:25],
            "incomplete_rows": sum(any(v is None or v == "" for v in row.values()) for row in rows),
            "preview_truncated": len(rows) > 25,
        }

    def _read_sample(
        self, sql: str, *, error_sql_key: str = "safe_sql",
    ) -> tuple[str, list[dict[str, Any]]] | dict[str, Any]:
        """返回校验后的 SQL 和样本，失败时返回工具错误。多查一行以识别截断。"""
        guard = validate_and_rewrite_sql(sql, max_rows=MAX_SAMPLE_ROWS + 1)
        if not guard.allowed:
            self._cite(["MET-011", "MET-012"])
            return {"ok": False, "blocked_by_ast_guard": True, "error": guard.reason}
        try:
            rows = execute_readonly_sql(self.engine, guard.safe_sql)
        except Exception as exc:
            return {
                "ok": False, "error": f"只读 SQL 执行报错: {exc}",
                error_sql_key: guard.safe_sql,
                "retryable": is_transient_query_error(exc),
            }
        if len(rows) > MAX_SAMPLE_ROWS:
            return {
                "ok": False, "truncated_sample": True,
                "error": f"超过 {MAX_SAMPLE_ROWS} 行。请聚合或明确取样后重试，避免截断偏差。",
            }
        return guard.safe_sql, rows

    def _tool_run_welch_ttest(self, args: WelchTTestArgs) -> dict[str, Any]:
        if args.group_a_value == args.group_b_value:
            return {"ok": False, "error": "两组取值必须不同。"}
        sample = self._read_sample(args.sql)
        if isinstance(sample, dict):
            return sample
        safe_sql, rows = sample
        if not rows:
            return {"ok": False, "error": "查询结果为空，无法执行 Welch t 检验。", "safe_sql": safe_sql}
        missing = [c for c in (args.group_col, args.value_col) if c not in rows[0]]
        if missing:
            return {
                "ok": False,
                "error": f"查询结果中缺少列 {missing}，可用列: {list(rows[0].keys())}",
                "safe_sql": safe_sql,
            }
        try:
            ga = [float(r[args.value_col]) for r in rows if str(r.get(args.group_col)) == args.group_a_value and r.get(args.value_col) is not None]
            gb = [float(r[args.value_col]) for r in rows if str(r.get(args.group_col)) == args.group_b_value and r.get(args.value_col) is not None]
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": f"数值列 '{args.value_col}' 转换浮点数失败: {exc}", "safe_sql": safe_sql}
        self._cite(["MET-008"])
        res = welch_ttest(ga, gb, label_a=args.group_a_value, label_b=args.group_b_value)
        res["safe_sql"] = safe_sql
        res["value_col"] = args.value_col
        return res

    def _tool_run_correlation_or_pareto(self, args: CorrelationOrParetoArgs) -> dict[str, Any]:
        sample = self._read_sample(args.sql)
        if isinstance(sample, dict):
            return sample
        safe_sql, rows = sample
        if not rows:
            return {"ok": False, "error": "查询结果为空，无法执行相关性或帕累托分析。", "safe_sql": safe_sql}
        missing = [c for c in (args.col_x, args.col_y) if c not in rows[0]]
        if missing:
            return {
                "ok": False,
                "error": f"查询结果中缺少列 {missing}，可用列: {list(rows[0].keys())}",
                "safe_sql": safe_sql,
            }
        if args.mode == "correlation":
            try:
                xs = [float(r[args.col_x]) for r in rows if r.get(args.col_x) is not None and r.get(args.col_y) is not None]
                ys = [float(r[args.col_y]) for r in rows if r.get(args.col_x) is not None and r.get(args.col_y) is not None]
            except (TypeError, ValueError) as exc:
                return {"ok": False, "error": f"相关分析列包含非数值内容: {exc}", "safe_sql": safe_sql}
            self._cite(["MET-008"])
            res = pearson_correlation(xs, ys, x_name=args.col_x, y_name=args.col_y)
            res["safe_sql"] = safe_sql
            return res

        self._cite(["MET-009"])
        try:
            res = pareto_breakdown(rows, group_col=args.col_x, value_col=args.col_y)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": f"帕累托数值列 '{args.col_y}' 转换失败: {exc}", "safe_sql": safe_sql}
        res["safe_sql"] = safe_sql
        if res.get("ok") and res.get("items"):
            self.last_chart = {
                "title": f"{args.col_x} 帕累托贡献拆解 (%)",
                "x": "group",
                "y": "share_pct",
                "rows": res["items"][:8],
            }
        return res

    def _tool_run_data_quality_profile(self, args: DataQualityProfileArgs) -> dict[str, Any]:
        sample = self._read_sample(args.sql, error_sql_key="sql")
        if isinstance(sample, dict):
            return sample
        safe_sql, rows = sample
        if not rows:
            return {"ok": False, "error": "查询结果为空，无法执行数据质量体检。", "safe_sql": safe_sql}
        if args.value_col not in rows[0]:
            return {
                "ok": False,
                "error": f"查询结果中不存在列 '{args.value_col}'，可用列: {list(rows[0].keys())}",
                "safe_sql": safe_sql,
            }

        raw_vals: list[float | None] = []
        for r in rows:
            val = r.get(args.value_col)
            if val is None:
                raw_vals.append(None)
                continue
            try:
                raw_vals.append(float(val))
            except (TypeError, ValueError):
                return {
                    "ok": False,
                    "error": f"列 '{args.value_col}' 包含非数值内容 '{val}'，无法做数值分布体检。",
                    "safe_sql": safe_sql,
                }

        self._cite(["MET-008"])
        res = profile_numeric_column(raw_vals, col_name=args.value_col, iqr_multiplier=args.iqr_multiplier)
        res["safe_sql"] = safe_sql
        return res

    def _tool_payment_bad_review_rates(self, args: PaymentBadReviewArgs) -> dict[str, Any]:
        self._cite(["MET-003", "MET-007", "MET-008"])
        return payment_bad_review_rates(self.engine, args.mode)

    def _tool_record_hypothesis(self, args: RecordHypothesisArgs) -> dict[str, Any]:
        result = self.evidence.get(args.evidence_id)
        if not result:
            return {"ok": False, "error": "请先运行统计检验，引用本次分析返回的有效 evidence_id。"}
        if any(card["evidence_id"] == args.evidence_id or card["code"] == args.code.upper()
               for card in self.hypotheses):
            return {"ok": False, "error": "本轮已记录该证据或假设编号。"}
        try:
            statement, verdict = evaluate(result, args.direction)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        rec = HypothesisRecord(
            session_id=self.session_id, code=args.code.upper(), statement=statement[:500],
            verdict=verdict, p_value=result.get("p_value"), effect_summary=result["conclusion"][:500],
            sql_used=result["safe_sql"],
        )
        # The graph publishes these cards with its final message. A restarted
        # tool node can then run again without creating duplicate hypotheses.
        if not self.defer_writes:
            self.db.add(rec)
            self.db.commit()
            self.db.refresh(rec)
        card = {
            "id": rec.id, "evidence_id": args.evidence_id, "direction": args.direction,
            "code": rec.code,
            "statement": rec.statement,
            "verdict": rec.verdict,
            "p_value": rec.p_value,
            "effect_summary": rec.effect_summary,
            "sql_used": rec.sql_used,
        }
        self.hypotheses.append(card)
        return {"ok": True, "hypothesis": card}

    def _tool_request_sensitive_export(self, args: RequestSensitiveExportArgs) -> dict[str, Any]:
        if self.export_decided:
            return {"ok": False, "error": "该分析已完成审批，不能再次发起导出。"}
        # 导出仅放宽敏感列限制，仍需校验表权限和只读语句。
        guard = validate_and_rewrite_sql(args.sql_query, max_rows=1000, allow_pii_export=True)
        if not guard.allowed:
            return {"ok": False, "blocked_by_ast_guard": True, "error": guard.reason}

        existing = self.db.exec(
            select(ExportApproval).where(
                ExportApproval.session_id == self.session_id,
                ExportApproval.status == "pending",
            )
        ).first()
        if existing:
            return {"ok": False, "error": f"本会话已有待审批申请 {existing.id}，请先完成该申请。"}

        try:
            rows = execute_readonly_sql(self.engine, guard.safe_sql)
        except Exception as exc:
            return {"ok": False, "error": f"导出预览 SQL 执行报错: {exc}", "safe_sql": guard.safe_sql}
        if not rows:
            return {"ok": False, "error": "没有可导出的明细，请调整筛选条件。"}
        self._cite(["MET-012"])
        try:
            approval = ExportApproval(
                session_id=self.session_id,
                requester_id=self.user.id,
                purpose=args.purpose,
                sql_query=guard.safe_sql,
                row_count=len(rows),
                status="pending",
            )
            if self.defer_writes:
                self.staged_export = (approval, fingerprint(guard.safe_sql, csv_bytes(rows)))
            else:
                self.db.add(approval)
                self.db.commit()
                self.db.refresh(approval)
        except Exception as exc:
            self.db.rollback()
            return {"ok": False, "error": f"创建导出审批单事务失败已回滚: {exc}"}

        return {
            "ok": True,
            "requires_approval": True,
            "approval_id": approval.id,
            "row_count": len(rows),
            "safe_sql": guard.safe_sql,
            "policy_refs": ["MET-012"],
            "message": f"已提交敏感数据明细导出申请（单号 {approval.id}，共 {len(rows)} 行），已暂停等待数据安全主管（manager）人工审批。",
        }


def apply_export_decision(
    db: Session,
    approval: ExportApproval,
    decision: Literal["approved", "rejected"],
    note: str,
    reviewer: User,
    *,
    commit: bool = True,
) -> dict[str, Any]:
    """通过条件更新确保同一申请只能被处理一次。"""
    if decision not in {"approved", "rejected"}:
        raise ValueError("审批决定无效。")
    try:
        changed = db.execute(
            update(ExportApproval)
            .where(ExportApproval.id == approval.id, ExportApproval.status == "pending")
            .values(status=decision, reviewer_id=reviewer.id, decided_at=utcnow(),
                    reviewer_note=note.strip() or ("主管批准导出" if decision == "approved" else "主管驳回导出"))
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            raise ValueError("审批已由其他请求完成，请刷新。")
        db.refresh(approval)
        if commit:
            db.commit()
            db.refresh(approval)
    except Exception:
        db.rollback()
        raise

    return {
        "approval_id": approval.id,
        "decision": decision,
        "status": approval.status,
        "row_count": approval.row_count,
        "reviewer": reviewer.display_name,
        "reviewer_note": approval.reviewer_note,
    }
