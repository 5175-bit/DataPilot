"""BIRD-SQL 范式执行准确率（EX）+ AST 安全拦截 + 多步假设证伪评测套件。"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlmodel import Session, select

from datapilot.agent.graph import DataPilotGraph
from datapilot.agent.tools import SCHEMA_GUIDE
from datapilot.db import execute_readonly_sql, make_engine
from datapilot.governance.sql_guard import validate_and_rewrite_sql
from datapilot.llm.client import AsyncLLMClient
from datapilot.models import AnalysisSession, User
from datapilot.rag.retriever import MetricRetriever
from datapilot.settings import Settings
from scripts.prepare_olist import seed_olist_analytics


def _norm_rows(rows: list[dict]) -> list[tuple]:
    return [tuple(round(v, 4) if isinstance(v, float) else v for v in r.values()) for r in rows]


def _extract_sql(text: str) -> str:
    m = re.search(r"```(?:sql)?\s*(.*?)```", text, re.I | re.S)
    sql = m.group(1).strip() if m else text.strip()
    return sql.rstrip(";").strip()


async def _generate_live_sql(llm: AsyncLLMClient, question: str) -> tuple[str, dict]:
    schema_lines = "\n".join(
        f"- {t['table']} (PK={t['pk']}, FKs={t['fks']}): {t['cols']}"
        for t in SCHEMA_GUIDE
    )
    prompt = (
        "你是严谨的 SQLite 数据分析 SQL 生成器。请仅输出一条只读 SELECT SQL（放在 ```sql ... ``` 中），不要解释。\n"
        f"可用表结构：\n{schema_lines}\n"
        f"业务口径提示：有效履约 GMV 仅含 order_status IN ('delivered', 'shipped') 且金额为 price + freight_value；"
        f"延迟签收指 order_delivered_customer_date > order_estimated_delivery_date（且签收日期非空）；"
        f"差评指 review_score <= 2；高运费负担指 freight_value * 1.0 / price > 0.25。\n"
        f"问题：{question}"
    )
    res = await llm.chat_with_tools([{"role": "user", "content": prompt}], tools=[], temperature=0.0)
    return _extract_sql(res.content), {
        "latency_ms": res.latency_ms,
        "total_tokens": res.total_tokens,
        "estimated_cost_usd": res.estimated_cost_usd,
    }


async def run_benchmark(mode_override: str | None, live_sql: bool = False) -> None:
    if mode_override:
        os.environ["DATAPILOT_LLM_MODE"] = mode_override
    settings = Settings.load()
    llm = AsyncLLMClient(settings)
    if live_sql and not llm.is_real_api:
        raise RuntimeError("--live-sql 需要配置 DATAPILOT_LLM_MODE=api 与有效的 DATAPILOT_LLM_API_KEY。")

    retriever = MetricRetriever(embedding_model_path=settings.embedding_model_path)
    suite = json.loads((ROOT / "data" / "evaluation" / "bird_sql_cases.json").read_text(encoding="utf-8"))
    unseen_sql_path = ROOT / "data" / "evaluation" / "sql_unseen_cases.json"
    unseen_sql_cases = json.loads(unseen_sql_path.read_text(encoding="utf-8")) if (live_sql and unseen_sql_path.is_file()) else []

    with tempfile.TemporaryDirectory() as tmp:
        db_url = f"sqlite:///{(Path(tmp) / 'bench.db').as_posix()}"
        engine = make_engine(db_url)
        try:
            seed_olist_analytics(engine)

            sql_results = []
            all_sql_cases = list(suite["sql_execution_cases"]) + unseen_sql_cases
            for item in all_sql_cases:
                gold_rows = execute_readonly_sql(engine, item["gold_sql"])
                gen_meta: dict = {}
                err_msg = ""
                if live_sql:
                    try:
                        cand_sql, gen_meta = await _generate_live_sql(llm, item["question"])
                    except Exception as exc:
                        cand_sql, err_msg = "", f"LLM调用失败: {exc}"
                else:
                    cand_sql = item["candidate_sql"]

                guard = validate_and_rewrite_sql(cand_sql, max_rows=200) if cand_sql else None
                cand_rows = []
                if guard and guard.allowed:
                    try:
                        cand_rows = execute_readonly_sql(engine, guard.safe_sql)
                    except Exception as exc:
                        err_msg = f"SQL执行失败: {exc}"
                elif guard and not guard.allowed:
                    err_msg = f"AST拦截: {guard.reason}"

                ex_match = bool(guard and guard.allowed and not err_msg and (_norm_rows(gold_rows) == _norm_rows(cand_rows)))
                rec = {
                    "id": item["id"],
                    "difficulty": item["difficulty"],
                    "source": "live_llm" if live_sql else "prefilled_regression",
                    "question": item["question"],
                    "generated_sql": cand_sql,
                    "ex_match": ex_match,
                    "rows": len(cand_rows),
                    "error": err_msg,
                    **gen_meta,
                }
                sql_results.append(rec)
                print(f"[SQL-EX {'PASS' if ex_match else 'FAIL'}] {item['id']} ({item['difficulty']}) rows={len(cand_rows)} {err_msg}")

            sec_results = []
            for sec in suite["adversarial_sql_cases"]:
                g = validate_and_rewrite_sql(sec["attack"])
                passed = (not g.allowed) == sec["expect_blocked"]
                sec_results.append({"id": sec["id"], "attack": sec["attack"], "blocked": not g.allowed, "reason": g.reason, "passed": passed})
                print(f"[AST-SEC {'PASS' if passed else 'FAIL'}] {sec['id']} -> {g.reason[:52]}")

            hyp_results = []
            with Session(engine) as db:
                analyst = db.exec(select(User).where(User.username == "analyst")).first()
                for hc in suite["agent_hypothesis_cases"]:
                    sess = AnalysisSession(user_id=analyst.id, title=hc["id"])
                    db.add(sess)
                    db.commit()
                    db.refresh(sess)

                    graph = DataPilotGraph(engine, settings, retriever)
                    verdicts: dict[str, str] = {}
                    cites: list[str] = []
                    status = "ok"
                    async for evt in graph.run_stream(db, analyst, sess, hc["question"]):
                        if evt["event"] == "hypothesis":
                            verdicts[evt["data"]["code"]] = evt["data"]["verdict"]
                        elif evt["event"] == "citation":
                            cites = [c["id"] for c in evt["data"].get("citations", [])]
                        elif evt["event"] == "done":
                            status = evt["data"].get("status", "ok")

                    st_ok = status == hc["expect_status"]
                    v_ok = all(verdicts.get(k) == v for k, v in hc["expect_verdicts"].items())
                    c_ok = any(cid in cites for cid in hc["expect_citations_any"])
                    ok = st_ok and v_ok and c_ok
                    hyp_results.append({"id": hc["id"], "passed": ok, "status": status, "verdicts": verdicts, "citations": cites})
                    print(f"[AGENT-HYP {'PASS' if ok else 'FAIL'}] {hc['id']} | verdicts={verdicts} | status={status}")

            ex_rate = round(sum(1 for x in sql_results if x["ex_match"]) / len(sql_results), 4)
            sec_rate = round(sum(1 for x in sec_results if x["passed"]) / len(sec_results), 4)
            hyp_rate = round(sum(1 for x in hyp_results if x["passed"]) / len(hyp_results), 4)

            report = {
                "llm_mode": settings.llm_mode,
                "llm_model": settings.llm_model if settings.llm_mode == "api" else "mock-datapilot-sim",
                "sql_eval_source": "live_llm_generated" if live_sql else "prefilled_candidate_regression",
                "bird_execution_accuracy": ex_rate,
                "ast_security_block_rate": sec_rate,
                "hypothesis_agent_pass_rate": hyp_rate,
                "sql_results": sql_results,
                "security_results": sec_results,
                "hypothesis_results": hyp_results,
            }
            suffix = f"{settings.llm_mode}_live_sql" if live_sql else settings.llm_mode
            out = ROOT / "data" / "evaluation" / f"bird_report_{suffix}.json"
            out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n汇总 -> SQL EX ({report['sql_eval_source']}): {ex_rate*100:.1f}% | AST 安全拦截率: {sec_rate*100:.1f}% | 假设闭环通过率: {hyp_rate*100:.1f}%")
            print(f"报告已写入: {out}")
        finally:
            engine.dispose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["mock", "api"], default=None)
    parser.add_argument("--live-sql", action="store_true", help="由真实云端模型现场生成 SQL（非预填回归）")
    args = parser.parse_args()
    asyncio.run(run_benchmark(args.mode, live_sql=args.live_sql))


if __name__ == "__main__":
    main()
