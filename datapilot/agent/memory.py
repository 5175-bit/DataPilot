"""构造会话上下文，按字段优先级压缩工具结果。"""
from __future__ import annotations

import json
from typing import Any

from ..models import AnalysisMessage, AnalysisSession

MAX_RECENT_TURNS = 6
HISTORY_LIMIT = 2 * MAX_RECENT_TURNS
MAX_TOOL_OUTPUT_CHARS = 2400


def truncate_observation(payload: Any, max_chars: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    raw = json.dumps(payload, ensure_ascii=False, default=str)
    if len(raw) <= max_chars:
        return raw
    # Keep each observation parseable. Drop large previews before dropping measured facts.
    def encode(value):
        return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))

    reduced = {"truncated": True, "original_chars": len(raw)}
    if not isinstance(payload, dict):
        return encode(reduced)
    priority = ("ok", "evidence_id", "has_evidence", "error", "warning", "row_count", "columns",
                "test", "p_value", "significant", "mean_diff", "group_a", "group_b", "r",
                "conclusion", "mode", "definition", "grouping", "n", "comparisons", "rows_preview", "items", "hits", "tables")
    for key in dict.fromkeys((*priority, *payload)):
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, list):
            kept = []
            for item in value:
                if len(encode({**reduced, key: [*kept, item]})) > max_chars:
                    break
                kept.append(item)
            if kept:
                reduced[key] = kept
        elif len(encode({**reduced, key: value})) <= max_chars:
            reduced[key] = value
        elif key == "error" and isinstance(value, str):
            brief = value[:160] + "…"
            if len(encode({**reduced, key: brief})) <= max_chars:
                reduced[key] = brief
    return encode(reduced)


def build_context_messages(
    system_prompt: str,
    session_obj: AnalysisSession,
    history: list[AnalysisMessage],
    user_question: str,
) -> list[dict[str, Any]]:
    if len(history) > MAX_RECENT_TURNS:
        older = history[:-MAX_RECENT_TURNS]
        pieces = [f"{'分析师' if m.role == 'user' else 'DataPilot'}: {m.content[:80].replace(chr(10), ' ')}" for m in older[-6:]]
        session_obj.rolling_summary = " | ".join(pieces)[:1500]

    msgs: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    if session_obj.rolling_summary:
        msgs.append({"role": "system", "content": f"【历史分析摘要】{session_obj.rolling_summary}"})
    for m in history[-MAX_RECENT_TURNS:]:
        if m.role in {"user", "assistant"} and m.content:
            msgs.append({"role": m.role, "content": m.content})
    msgs.append({"role": "user", "content": user_question})
    return msgs
