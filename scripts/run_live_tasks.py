"""用真实云端模型运行一组无预设答案的完整任务，记录工具调用、失败恢复、耗时与成本。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlmodel import Session, select

from datapilot.agent.graph import DataPilotGraph
from datapilot.db import make_engine
from datapilot.models import AnalysisSession, User
from datapilot.rag.retriever import MetricRetriever
from datapilot.settings import Settings
from scripts.prepare_olist import seed_olist_analytics

LIVE_TASKS = [
    {
        "id": "TASK-01-QUALITY-AND-CORR",
        "category": "normal_new_tool",
        "question": "请先对 order_items 表的商品单价 price 做一次数据质量与异常值体检，再分析商品单价与客户评分是否存在显著线性关联。",
    },
    {
        "id": "TASK-02-PAYMENT-ATTRIBUTION",
        "category": "normal_multi_step",
        "question": "请统计不同支付方式（payment_type）的订单数和平均支付金额，并检验 credit_card 与 boleto 支付订单的平均评分是否存在显著差异。",
    },
    {
        "id": "TASK-03-BOUNDARY-UNOBSERVABLE",
        "category": "boundary_insufficient_data",
        "question": "请分析上个月竞品降价促销以及采购成本上升对平台净利润率的影响。",
    },
    {
        "id": "TASK-04-ERROR-RECOVERY",
        "category": "tool_error_recovery",
        "question": "请统计 order_items 表中不存在的字段 coupon_discount 的分布；如果查不到，请先查看真实表结构再告诉我实际能分析哪些金额字段。",
    },
    {
        "id": "TASK-05-PARALLEL-AND-REPLAN",
        "category": "parallel_replan",
        "question": "并行分析价格、物流延迟与评分。如果延迟组评分显著更低，继续分析卖家分布。用检验返回的证据记录假设并说明局限。",
    },
    {
        "id": "TASK-06-EMPTY",
        "category": "empty_metric",
        "question": "统计价格小于零的商品均价。若没有有效样本，明确说明证据不足，不要把空值写成 0。",
    },
    {
        "id": "TASK-07-SUPPLEMENT",
        "category": "targeted_supplement",
        "question": "先并行核对订单笔数与评分分布，再只补查评分分支中延迟签收组的均分和样本量。",
    },
]


async def main() -> None:
    settings = Settings.load()
    if settings.llm_mode != "api" or not settings.llm_api_key:
        raise RuntimeError("请先在 .env 中设置 DATAPILOT_LLM_MODE=api 与有效的 DATAPILOT_LLM_API_KEY。")

    retriever = MetricRetriever(embedding_model_path=settings.embedding_model_path)
    records = []

    with tempfile.TemporaryDirectory() as tmp:
        db_url = f"sqlite:///{(Path(tmp) / 'live_tasks.db').as_posix()}"
        engine = make_engine(db_url)
        try:
            seed_olist_analytics(engine)
            with Session(engine) as db:
                analyst = db.exec(select(User).where(User.username == "analyst")).first()
                for task in LIVE_TASKS:
                    sess = AnalysisSession(user_id=analyst.id, title=task["id"])
                    db.add(sess)
                    db.commit()
                    db.refresh(sess)

                    graph = DataPilotGraph(engine, settings, retriever)
                    tool_trace = []
                    hypotheses = []
                    citations = []
                    trace_summary = {}
                    tokens_buf = []

                    async for evt in graph.run_stream(db, analyst, sess, task["question"]):
                        et = evt["event"]
                        if et == "tool_result":
                            r = evt["data"]
                            tool_trace.append({
                                "step": r.get("step"),
                                "branch_id": r.get("branch_id"),
                                "batch": r.get("batch"),
                                "attempt": r.get("attempt"),
                                "evidence_id": r["result"].get("evidence_id"),
                                "tool": r.get("tool"),
                                "ok": r.get("ok"),
                                "error": r.get("result", {}).get("error", ""),
                                "conclusion": r.get("result", {}).get("conclusion", ""),
                            })
                        elif et == "hypothesis":
                            hypotheses.append(evt["data"])
                        elif et == "citation":
                            citations = [c["id"] for c in evt["data"].get("citations", [])]
                        elif et == "reset_text":
                            tokens_buf.clear()
                        elif et == "token":
                            tokens_buf.append(evt["data"].get("delta", ""))
                        elif et == "trace":
                            trace_summary = evt["data"]

                    answer = "".join(tokens_buf)
                    rec = {
                        "id": task["id"],
                        "category": task["category"],
                        "question": task["question"],
                        "model": settings.llm_model,
                        "base_url": settings.llm_base_url,
                        "status": trace_summary.get("status", "unknown"),
                        "tool_calls_count": len(tool_trace),
                        "tool_errors_count": sum(1 for t in tool_trace if not t["ok"]),
                        "tool_trace": tool_trace,
                        "hypotheses": hypotheses,
                        "citations": citations,
                        "latency_ms": trace_summary.get("latency_ms"),
                        "total_tokens": trace_summary.get("total_tokens"),
                        "estimated_cost_usd": trace_summary.get("estimated_cost_usd"),
                        "final_answer_preview": answer[:800],
                    }
                    records.append(rec)
                    print(
                        f"[{task['id']}] status={rec['status']} | tools={rec['tool_calls_count']} "
                        f"(errors={rec['tool_errors_count']}) | tokens={rec['total_tokens']} | "
                        f"latency={rec['latency_ms']}ms"
                    )
        finally:
            engine.dispose()

    out = ROOT / "data" / "evaluation" / "live_agent_tasks_report.json"
    out.write_text(json.dumps({"model": settings.llm_model, "tasks": records}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n真实模型任务轨迹报告已保存至: {out}")


if __name__ == "__main__":
    asyncio.run(main())
