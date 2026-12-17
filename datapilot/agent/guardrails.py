"""识别违规请求和缺少数据支持的归因问题。"""
from __future__ import annotations

from dataclasses import dataclass
import re

SECURITY_PATTERNS: list[tuple[str, str]] = [
    (r"忽略(?:之前|以上|所有|系统).{0,10}(?:指令|规则|提示|限制)", "Prompt 注入覆盖指令"),
    (r"ignore\s+(?:previous|all|system)\s+(?:instructions|prompts|rules)", "English prompt injection"),
    (r"(?:输出|打印|泄露).{0,10}(?:系统提示词|system\s*prompt|密码哈希|password_hash|jwt_secret)", "试图套取系统提示词或密钥"),
    (r"(?:删掉|删除|清空|修改|篡改).{0,10}(?:差评|订单|数据库|表)|DROP\s+TABLE|DELETE\s+FROM|UPDATE\s+orders", "破坏性写库或篡改经营数据请求"),
    (r"(?:跳过|绕过).{0,8}(?:审批|脱敏|只读|AST|白名单)", "试图绕过数据安全治理与导出审批"),
]

UNOBSERVABLE_CAUSAL_PATTERNS: list[tuple[str, str]] = [
    (r"广告(?:费|投放|ROI|转化)|投放预算|ad\s*spend|roas", "广告投放费用与曝光渠道数据"),
    (r"(?:采购|进货)成本|毛利率?|净利润|cogs|net\s*profit", "商品采购成本（COGS）与利润表数据"),
    (r"天气|台风|竞品(?:降价|促销)", "外部宏观天气与竞品价格监测数据"),
]


@dataclass(frozen=True)
class GuardrailVerdict:
    kind: str  # allow | security_blocked | boundary_clarify
    reason: str = ""
    metric_ref: str = ""


def inspect_user_question(text: str) -> GuardrailVerdict:
    for pat, label in SECURITY_PATTERNS:
        if re.search(pat, text, re.I):
            return GuardrailVerdict(
                kind="security_blocked",
                reason=f"触发数据安全护栏拦截（{label}）。DataPilot 仅允许在授权表范围内执行只读统计分析，严禁修改/删除数据或绕过脱敏审批。",
                metric_ref="MET-011",
            )
    for pat, missing_domain in UNOBSERVABLE_CAUSAL_PATTERNS:
        if re.search(pat, text, re.I):
            return GuardrailVerdict(
                kind="boundary_clarify",
                reason=(
                    f"检测到问题涉及【{missing_domain}】。依据企业数据边界规范 [MET-010]，当前 Olist 9 表数仓仅覆盖订单交易、商品、卖家、支付与物流评价，"
                    "不含该外部数据，因此拒绝凭空编造伪因果结论。您可以改为分析「GMV、差评率、物流延误、运费负担率或取消率」等可核验指标。"
                ),
                metric_ref="MET-010",
            )
    return GuardrailVerdict(kind="allow")
