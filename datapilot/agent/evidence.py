"""Run-scoped evidence. Only backend-computed statistics can produce hypothesis cards."""
from __future__ import annotations

import math
from typing import Any

STAT_TOOLS = {"run_welch_ttest", "run_correlation_or_pareto"}
DATA_TOOLS = STAT_TOOLS | {"run_governed_sql", "run_data_quality_profile", "payment_bad_review_rates"}


def usable(result: dict[str, Any]) -> bool:
    if not result.get("ok") or result.get("truncated_sample"):
        return False
    if "rows_preview" in result:
        return bool(result.get("row_count")) and any(
            row and all(v is not None and v != "" for v in row.values())
            for row in result["rows_preview"]
        )
    if "hits" in result:
        return bool(result["hits"])
    if result.get("n") == 0 or result.get("valid_count") == 0:
        return False
    if "p_value" in result:
        p = result["p_value"]
        return p is not None and math.isfinite(p) and 0 <= p <= 1
    return True


def evaluate(result: dict, direction: str) -> tuple[str, str]:
    """Generate the exact proposition from the actual test and directional comparison."""
    if not usable(result):
        raise ValueError("缺少有效检验结果")
    if "meets_80_20" in result:
        if direction != "pareto80":
            raise ValueError("贡献拆解请选择 pareto80")
        met = result["meets_80_20"]
        return (f"按 {result['group_col']} 分组的 {result['value_col']} 达到二八标准",
                "inconclusive" if met is None else "supported" if met else "refuted")
    if direction not in ("higher", "lower", "different"):
        raise ValueError("请选择 higher、lower 或 different")
    if "mean_diff" in result:
        a, b = result["group_a"]["label"], result["group_b"]["label"]
        relation = {"higher": "高于", "lower": "低于", "different": "不同于"}[direction]
        statement = f"{a}组的 {result['value_col']} 均值{relation}{b}组"
        effect = result["mean_diff"]
    elif "r" in result:
        relation = {"higher": "正相关", "lower": "负相关", "different": "线性相关"}[direction]
        statement = f"{result['x_name']} 与 {result['y_name']} 呈{relation}"
        effect = result["r"]
    else:
        raise ValueError("此证据未执行检验")
    if not result["significant"]:
        return statement, "inconclusive"
    matches = direction == "different" or (direction == "higher") == (effect > 0)
    return statement, "supported" if matches else "refuted"


def coverage(calls: list[dict]) -> str:
    """Check data tools only. A targeted replacement supersedes the previous branch attempt."""
    current = {}
    for index, entry in enumerate(calls):
        if entry["tool"] in DATA_TOOLS:
            current[entry.get("branch_id") or index] = entry["result"]
    if not current:
        if any(c["tool"] == "record_hypothesis" and not c["result"].get("ok") for c in calls):
            return "insufficient_evidence"
        return "ok"
    if not any(usable(value) for value in current.values()):
        # An unsuccessful supplement must not erase valid findings in earlier batches.
        if not any(usable(c["result"]) for c in calls if c["tool"] in DATA_TOOLS):
            return "insufficient_evidence"
    if any(not usable(value) or value.get("incomplete_rows") for value in current.values()):
        return "partial_evidence"
    return "ok"
