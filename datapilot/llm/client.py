"""兼容 OpenAI 接口的异步聊天客户端。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import json
from time import perf_counter
from typing import Any

import httpx

from ..settings import Settings


@dataclass
class LLMCallResult:
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    engine: str = "mock_simulator"
    model: str = "mock-datapilot-sim"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    ttft_ms: float = 0.0
    latency_ms: float = 0.0
    estimated_cost_usd: float = 0.0


def _estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    m = model.lower()
    if "deepseek" in m:
        in_r, out_r = 0.27 / 1_000_000, 1.10 / 1_000_000
    elif "qwen" in m:
        in_r, out_r = 0.40 / 1_000_000, 1.20 / 1_000_000
    else:
        in_r, out_r = 0.50 / 1_000_000, 1.50 / 1_000_000
    return round(prompt_tokens * in_r + completion_tokens * out_r, 6)


TOOL_MARKUP_PREFIXES = ("<｜｜dsml｜｜", "</｜｜dsml｜｜", "<||dsml||", "</||dsml||")


def contains_tool_markup(content: str) -> bool:
    normalized = content.casefold()
    return any(marker in normalized for marker in TOOL_MARKUP_PREFIXES)


class AsyncLLMClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.on_text: Callable[[str], None] | None = None
        self.required_tool: str | None = None

    @property
    def is_real_api(self) -> bool:
        return self.settings.llm_mode == "api" and bool(self.settings.llm_api_key)

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float = 0.1,
    ) -> LLMCallResult:
        if not self.is_real_api:
            raise RuntimeError("Cloud LLM API not configured (set DATAPILOT_LLM_MODE=api and DATAPILOT_LLM_API_KEY)")

        url = f"{self.settings.llm_base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {self.settings.llm_api_key}", "Content-Type": "application/json"}
        payload: dict[str, Any] = {"model": self.settings.llm_model, "messages": messages, "temperature": temperature}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = (
                {"type": "function", "function": {"name": self.required_tool}} if self.required_tool else "auto"
            )

        if self.on_text is not None:
            payload.update(stream=True, stream_options={"include_usage": True})
        started = perf_counter()
        first_text = 0.0

        def emit(text: str) -> None:
            nonlocal first_text
            if text and self.on_text:
                if not first_text:
                    first_text = (perf_counter() - started) * 1000
                self.on_text(text)

        last_err: Exception | None = None
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(self.settings.llm_timeout_sec, connect=10.0)) as client:
                    if self.on_text is not None:
                        async with client.stream("POST", url, headers=headers, json=payload) as resp:
                            if resp.status_code in (400, 422) and "stream_options" in payload:
                                payload.pop("stream_options")
                                continue
                            resp.raise_for_status()
                            if "text/event-stream" in resp.headers.get("content-type", ""):
                                data = await _read_completion(resp, emit)
                            else:
                                await resp.aread()
                                data = resp.json()
                    else:
                        resp = await client.post(url, headers=headers, json=payload)
                        resp.raise_for_status()
                        data = resp.json()
                    latency_ms = round((perf_counter() - started) * 1000, 2)
                    msg = data["choices"][0]["message"]
                    usage = data.get("usage") or {}
                    pt, ct = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
                    tt = int(usage.get("total_tokens", pt + ct))

                    parsed_tools = []
                    for tc in msg.get("tool_calls") or []:
                        fn = tc.get("function", {})
                        raw_args = fn.get("arguments", "{}")
                        try:
                            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                        except json.JSONDecodeError:
                            args = {"_raw_invalid_json": raw_args}
                        parsed_tools.append({"id": tc.get("id", f"call_{len(parsed_tools)+1}"), "name": fn.get("name", ""), "arguments": args})

                    return LLMCallResult(
                        content=msg.get("content") or "",
                        tool_calls=parsed_tools,
                        engine="cloud_api_agent",
                        model=self.settings.llm_model,
                        prompt_tokens=pt,
                        completion_tokens=ct,
                        total_tokens=tt,
                        ttft_ms=round(first_text, 2),
                        latency_ms=latency_ms,
                        estimated_cost_usd=_estimate_cost_usd(self.settings.llm_model, pt, ct),
                    )
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_err = exc
                if first_text:  # Never replay a partly delivered answer.
                    break
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in {429, 500, 502, 503, 504}:
                    break
                if attempt < 2:
                    await asyncio.sleep(0.6 * (2 ** attempt))
                    continue
                break
        raise RuntimeError(f"云端模型调用失败: {last_err}")


async def _read_completion(resp: httpx.Response, emit: Callable[[str], None]) -> dict:
    """Assemble OpenAI SSE content, tool argument fragments and the trailing usage frame."""
    parts: list[str] = []
    calls: dict[int, dict] = {}
    usage = {}
    finished = False
    async for line in resp.aiter_lines():
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            finished = True
            break
        if not raw:
            continue
        frame = json.loads(raw)
        if frame.get("error"):
            raise RuntimeError("上游模型返回错误事件")
        usage = frame.get("usage") or usage
        for choice in frame.get("choices") or []:
            if choice.get("index", 0) != 0:
                continue
            end = choice.get("finish_reason")
            if end is not None:
                if end not in ("stop", "tool_calls", "function_call"):
                    raise RuntimeError("上游输出提前中止")
                finished = True
            delta = choice.get("delta") or {}
            for item in delta.get("tool_calls") or []:
                idx = item.get("index", 0)
                call = calls.setdefault(idx, {"id": f"call_{idx}", "function": {"name": "", "arguments": ""}})
                if item.get("id"):
                    call["id"] = item["id"]
                for key in ("name", "arguments"):
                    call["function"][key] += (item.get("function") or {}).get(key) or ""
            if text := delta.get("content"):
                parts.append(text)
                if not calls:
                    emit(text)
    if not finished or (not calls and not parts):
        raise RuntimeError("上游响应为空或连接提前结束")
    return {"choices": [{"message": {"content": "".join(parts),
            "tool_calls": [calls[i] for i in sorted(calls)]}}], "usage": usage}
