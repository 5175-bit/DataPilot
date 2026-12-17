"""校验只读 SQL 的表和敏感列权限，并限制返回行数。"""
from __future__ import annotations

from dataclasses import dataclass
import sqlglot
from sqlglot import exp

ALLOWED_TABLES: frozenset[str] = frozenset({
    "orders",
    "order_items",
    "order_payments",
    "order_reviews",
    "customers",
    "sellers",
    "products",
    "category_translation",
    "geolocation",
})

SENSITIVE_PII_COLUMNS: frozenset[str] = frozenset({
    "customer_zip_code_prefix",
    "customer_unique_id",
})

FORBIDDEN_EXPRESSION_NAMES: tuple[str, ...] = (
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Create",
    "Alter",
    "Command",
    "Pragma",
    "Transaction",
)


@dataclass(frozen=True)
class SQLGuardResult:
    allowed: bool
    safe_sql: str = ""
    reason: str = ""
    tables_used: list[str] | None = None
    limit_applied: int | None = None


def validate_and_rewrite_sql(
    raw_sql: str,
    max_rows: int = 200,
    allow_pii_export: bool = False,
) -> SQLGuardResult:
    cleaned = (raw_sql or "").strip().rstrip(";").strip()
    if not cleaned:
        return SQLGuardResult(allowed=False, reason="SQL 语句不能为空。")

    try:
        statements = sqlglot.parse(cleaned)
    except Exception as exc:
        return SQLGuardResult(allowed=False, reason=f"SQL 语法解析失败: {exc}")

    if len(statements) != 1 or statements[0] is None:
        return SQLGuardResult(allowed=False, reason="安全拦截：严禁单次提交多条 SQL 语句（防堆叠注入）。")

    tree = statements[0]

    for cls_name in FORBIDDEN_EXPRESSION_NAMES:
        expr_cls = getattr(exp, cls_name, None)
        if expr_cls is not None and tree.find(expr_cls) is not None:
            return SQLGuardResult(allowed=False, reason=f"安全拦截：检测到禁止的操作类型 `{cls_name}`，仅允许只读 SELECT 分析。")

    if not isinstance(tree, (exp.Select, exp.Union)):
        return SQLGuardResult(allowed=False, reason="安全拦截：顶层语句必须是只读 SELECT 查询。")

    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE) if cte.alias_or_name}
    physical_tables: list[str] = []
    for tbl in tree.find_all(exp.Table):
        tname = (tbl.name or "").lower()
        if not tname or tname in cte_names:
            continue
        if tname not in ALLOWED_TABLES:
            return SQLGuardResult(
                allowed=False,
                reason=f"表权限拒绝：表 `{tname}` 不在授权分析白名单内（严禁访问账号密码或系统内部表）。",
            )
        if tname not in physical_tables:
            physical_tables.append(tname)

    if not physical_tables:
        return SQLGuardResult(allowed=False, reason="查询必须引用至少一张受治理的业务数据表。")

    # MIN、MAX 和 GROUP_CONCAT 仍可能返回原值，因此仅豁免 COUNT。
    if not allow_pii_export:
        for sel in tree.find_all(exp.Select):
            for proj in sel.expressions:
                for col in proj.find_all(exp.Column):
                    cname = (col.name or "").lower()
                    if cname in SENSITIVE_PII_COLUMNS and col.find_ancestor(exp.Count) is None:
                        return SQLGuardResult(
                            allowed=False,
                            reason=(
                                f"隐私合规拦截：字段 `{cname}` 属于客户敏感标识，仅支持参与 COUNT 聚合统计或 GROUP BY，"
                                "禁止明文输出或经由 GROUP_CONCAT/MIN/MAX 等聚合泄露；若需导出底层明细请发起敏感数据导出审批（HITL）。"
                            ),
                        )
                if "customers" in physical_tables:
                    for star in proj.find_all(exp.Star):
                        if star.find_ancestor(exp.Count) is None:
                            return SQLGuardResult(
                                allowed=False,
                                reason="隐私合规拦截：关联 `customers` 表时禁止使用 `SELECT *` 或 `表别名.*`，请显式指定非敏感分析字段（如 customer_state, customer_city）。",
                            )

    applied_limit = max_rows
    limit = tree.args.get("limit")
    if limit is not None and isinstance(limit.expression, exp.Literal) and limit.expression.is_int:
        applied_limit = min(max(1, int(limit.expression.this)), max_rows)
    tree = tree.limit(applied_limit)

    return SQLGuardResult(
        allowed=True,
        safe_sql=tree.sql(),
        tables_used=physical_tables,
        limit_applied=applied_limit,
    )
