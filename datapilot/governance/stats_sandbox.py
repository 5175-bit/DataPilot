"""计算 Welch t 检验、Pearson 相关、帕累托贡献及数值分布。"""
from __future__ import annotations

from typing import Any
import math
import numpy as np
from scipy import stats


def welch_ttest(
    group_a: list[float],
    group_b: list[float],
    label_a: str = "实验组/异常组",
    label_b: str = "对照组/正常组",
    alpha: float = 0.05,
) -> dict[str, Any]:
    a = np.asarray(group_a, dtype=float)
    b = np.asarray(group_b, dtype=float)
    a = a[np.isfinite(a)]
    b = b[np.isfinite(b)]

    if len(a) < 2 or len(b) < 2:
        return {"ok": False, "error": "每组至少需要 2 个有效样本才能执行双样本 t 检验。"}

    mean_a, mean_b = float(np.mean(a)), float(np.mean(b))
    std_a, std_b = float(np.std(a, ddof=1)), float(np.std(b, ddof=1))
    diff = mean_a - mean_b

    if std_a == std_b == 0 or not all(map(math.isfinite, (std_a, std_b, diff))):
        return {"ok": False, "error": "组内方差均为零或样本异常，无法估计标准误。"}
    t_res = stats.ttest_ind(a, b, equal_var=False)
    t_stat = float(t_res.statistic)
    p_val = float(t_res.pvalue)

    if not math.isfinite(t_stat) or not math.isfinite(p_val):
        return {"ok": False, "error": "检验统计量无效。"}
    pooled_sd = math.hypot(std_a, std_b) / math.sqrt(2)
    cohens_d = round(diff / pooled_sd, 4)

    significant = bool(p_val < alpha)
    sig_level = "极显著 (p < 0.001)" if p_val < 0.001 else ("显著 (p < 0.05)" if significant else "不显著 (p >= 0.05)")

    return {
        "ok": True,
        "test": "Welch Two-Sample t-test",
        "group_a": {"label": label_a, "n": int(len(a)), "mean": round(mean_a, 4), "std": round(std_a, 4)},
        "group_b": {"label": label_b, "n": int(len(b)), "mean": round(mean_b, 4), "std": round(std_b, 4)},
        "mean_diff": diff,
        "t_stat": round(t_stat, 4),
        "p_value": p_val,
        "cohens_d": cohens_d,
        "significant": significant,
        "significance_label": sig_level,
        "conclusion": (
            f"【统计显著】{label_a}均值({mean_a:.2f}) 与 {label_b}均值({mean_b:.2f}) 差值为 {diff:+.2f}，"
            f"t={t_stat:.2f}, p={p_val:.2e} ({sig_level})，效应量 Cohen's d={cohens_d:.2f}，数据强烈支持组间存在真实差异。"
            if significant
            else f"【统计不显著 / 原假设未推翻】{label_a}均值({mean_a:.2f}) 与 {label_b}均值({mean_b:.2f}) 差值仅 {diff:+.2f}，"
                 f"p={p_val:.4f} >= {alpha}，观测差异可能源于随机波动，该假设不被数据支持。"
        ),
    }


def pearson_correlation(
    xs: list[float],
    ys: list[float],
    x_name: str = "自变量 X",
    y_name: str = "因变量 Y",
    alpha: float = 0.05,
) -> dict[str, Any]:
    x = np.asarray(xs, dtype=float)
    y = np.asarray(ys, dtype=float)
    if len(x) != len(y):
        return {"ok": False, "error": "两列必须逐行配对。"}
    mask = np.isfinite(x) & np.isfinite(y)
    x, y = x[mask], y[mask]
    if len(x) < 3:
        return {"ok": False, "error": "至少需要 3 对有效观测值才能计算相关系数。"}
    if np.std(x) < 1e-9 or np.std(y) < 1e-9:
        return {"ok": False, "error": "变量缺乏波动，无法计算相关性。"}

    r_val, p_val = stats.pearsonr(x, y)
    r_f, p_f = float(r_val), float(p_val)
    if not math.isfinite(r_f) or not math.isfinite(p_f):
        return {"ok": False, "error": "相关系数或 p 值无效。"}
    significant = bool(p_f < alpha and abs(r_f) >= 0.15)

    return {
        "ok": True,
        "test": "Pearson Correlation",
        "n": int(len(x)),
        "x_name": x_name,
        "y_name": y_name,
        "r": round(r_f, 4),
        "p_value": p_f,
        "significant": significant,
        "methodology_note": "统计相关性仅衡量线性伴随关系，本身不直接构成因果证明，需结合业务逻辑与混杂因素排查。",
        "conclusion": (
            f"{x_name} 与 {y_name} 呈显著{'正' if r_f > 0 else '负'}相关（r={r_f:.3f}, p={p_f:.2e}）。"
            if significant
            else f"{x_name} 与 {y_name} 未同时满足显著性和效应量标准（r={r_f:.3f}, p={p_f:.3g}），证据不足。"
        ),
    }


def pareto_breakdown(rows: list[dict[str, Any]], group_col: str, value_col: str) -> dict[str, Any]:
    totals: dict[str, float] = {}
    for row in rows:
        if row.get(value_col) is None:
            continue
        value = float(row[value_col])
        if not math.isfinite(value) or value < 0:
            return {"ok": False, "error": "贡献拆解要求非负、有限、可加的数值。"}
        group = str(row.get(group_col) if row.get(group_col) is not None else "未知")
        totals[group] = totals.get(group, 0.0) + value
    ranked = sorted(totals.items(), key=lambda pair: (-pair[1], pair[0]))
    total = sum(totals.values())
    if total <= 0 or not math.isfinite(total):
        return {"ok": False, "error": "总量为零或无效，无法做帕累托拆解。"}

    top_k = math.ceil(len(ranked) / 5)
    top_share = 100 * (sum(v for _, v in ranked[:top_k]) / total)
    top3 = 100 * (sum(v for _, v in ranked[:3]) / total)
    cumulative = 0.0
    items = []
    needed = None
    for idx, (group, value) in enumerate(ranked, 1):
        cumulative += value
        if needed is None and cumulative >= 0.8 * total:
            needed = idx
        if idx <= 10:
            items.append({"group": group, "value": value, "share_pct": round(100 * (value / total), 2),
                          "cumulative_pct": round(100 * (cumulative / total), 2)})
    meets = top_share >= 80 if len(ranked) >= 5 else None
    label = "不足 5 组，仅描述占比" if meets is None else ("达到二八标准" if meets else "未达到二八标准")
    return {
        "ok": True, "total": total, "groups_count": len(ranked), "group_col": group_col,
        "value_col": value_col, "top3_concentration_pct": round(top3, 2),
        "top20_count": top_k, "top20_share_pct": round(top_share, 2),
        "groups_to_80": needed, "meets_80_20": meets, "items": items,
        "conclusion": f"共 {len(ranked)} 组，前 20%（向上取整为 {top_k} 组）贡献 {top_share:.2f}%，"
                      f"累计达到 80% 需要 {needed} 组。{label}。",
    }


def profile_numeric_column(
    values: list[float | None],
    col_name: str = "数值列",
    iqr_multiplier: float = 1.5,
) -> dict[str, Any]:
    """数值列缺失率、分位数与 IQR 异常值体检（用于检验前排查偏态与极值干扰）。"""
    total_count = len(values)
    valid_vals: list[float] = []
    for v in values:
        if v is None:
            continue
        fv = float(v)
        if np.isfinite(fv):
            valid_vals.append(fv)

    valid_count = len(valid_vals)
    missing_count = total_count - valid_count
    missing_rate_pct = round(100.0 * missing_count / total_count, 2) if total_count > 0 else 0.0

    if valid_count < 3:
        return {
            "ok": False,
            "error": "有效数值样本不足 3 个，无法计算分位数与 IQR 异常值体检。",
            "col_name": col_name,
            "total_count": total_count,
            "valid_count": valid_count,
            "missing_count": missing_count,
            "missing_rate_pct": missing_rate_pct,
        }

    arr = np.asarray(valid_vals, dtype=float)
    mean_v = float(np.mean(arr))
    median_v = float(np.median(arr))
    std_v = float(np.std(arr, ddof=1))
    q1, q3 = [float(x) for x in np.percentile(arr, [25, 75])]
    iqr = q3 - q1
    lower_fence = q1 - iqr_multiplier * iqr
    upper_fence = q3 + iqr_multiplier * iqr
    outliers = arr[(arr < lower_fence) | (arr > upper_fence)]
    outlier_count = int(len(outliers))
    outlier_rate_pct = round(100.0 * outlier_count / valid_count, 2)
    skewed = bool(std_v > 1e-9 and abs(mean_v - median_v) / std_v >= 0.3)

    return {
        "ok": True,
        "test": "Numeric Distribution & IQR Outlier Profile",
        "col_name": col_name,
        "total_count": total_count,
        "valid_count": valid_count,
        "missing_count": missing_count,
        "missing_rate_pct": missing_rate_pct,
        "mean": round(mean_v, 4),
        "median": round(median_v, 4),
        "std": round(std_v, 4),
        "min": round(float(np.min(arr)), 4),
        "q1": round(q1, 4),
        "q3": round(q3, 4),
        "max": round(float(np.max(arr)), 4),
        "iqr": round(iqr, 4),
        "lower_fence": round(lower_fence, 4),
        "upper_fence": round(upper_fence, 4),
        "outlier_count": outlier_count,
        "outlier_rate_pct": outlier_rate_pct,
        "skewed": skewed,
        "conclusion": (
            f"列 {col_name} 共 {total_count} 行（缺失 {missing_count} 行 / {missing_rate_pct:.1f}%），"
            f"均值 {mean_v:.2f}、中位数 {median_v:.2f}（Q1={q1:.2f}, Q3={q3:.2f}），"
            f"按 {iqr_multiplier}xIQR 检出异常值 {outlier_count} 个（{outlier_rate_pct:.1f}%）。"
            + ("均值与中位数偏离较大，存在明显偏态，建议配合中位数解读。" if skewed else "均值与中位数接近，分布相对对称。")
        ),
    }
