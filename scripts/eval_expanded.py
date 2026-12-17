"""Supplement the original live benchmark on isolated deterministic SQLite databases."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sqlmodel import Session
from datapilot.agent.graph import DataPilotGraph
from datapilot.db import execute_readonly_sql, make_engine
from datapilot.governance.sql_guard import validate_and_rewrite_sql
from datapilot.llm.client import AsyncLLMClient
from datapilot.models import User, AnalysisSession
from datapilot.rag.retriever import MetricRetriever
from datapilot.settings import Settings
from scripts.eval_bird import _generate_live_sql, _norm_rows
from scripts.prepare_olist import seed_olist_analytics
from scripts.expanded_tasks import agent_cases, reference

DATA = ROOT / "data/evaluation"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, obj):
    part = path.with_suffix(".part")
    part.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    part.replace(path)


def cases_for(group):
    base = load(DATA / "bird_sql_cases.json")
    if group == "agent":
        return [dict(x, kind="legacy") for x in base["agent_hypothesis_cases"]] + list(agent_cases())
    old = base["sql_execution_cases"] + load(DATA / "sql_unseen_cases.json")
    return [dict(id=x["id"], question=x["question"], difficulty=x["difficulty"],
                 gold_sql=x["gold_sql"], kind="legacy") for x in old] + load(DATA / "expanded_sql_cases.json")


def prepare(engine, group, case):
    if group == "sql":
        gold = _norm_rows(execute_readonly_sql(engine, case["gold_sql"]))
        if not gold or len(gold) > 200:
            raise ValueError(case["id"])
        return dict(rows=gold)
    if case["kind"] == "legacy":
        return {k: v for k, v in case.items() if k.startswith("expect_")}
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(case["reference_sql"]).fetchall()
    return reference(case, rows)


async def run_agent(engine, settings, retriever, question):
    graph = DataPilotGraph(engine, settings, retriever)
    events, parts = [], []
    with Session(engine) as db:
        user = db.get(User, "usr_analyst")
        session = AnalysisSession(user_id=user.id)
        db.add(session)
        db.commit()
        db.refresh(session)
        async for event in graph.run_stream(db, user, session, question):
            key, data = event["event"], event["data"]
            if key == "token":
                parts.append(data["delta"])
            elif key == "reset_text":
                parts.clear()
            elif key in {"tool_result", "citation", "trace", "done", "hypothesis", "error", "approval_required"}:
                events.append(event)
    trace = next((e["data"] for e in events if e["event"] == "trace"), {})
    return dict(events=events, answer="".join(parts), trace=trace, status=trace.get("status", "missing"))


def evaluate_sql(engine, raw, gold):
    guard = validate_and_rewrite_sql(raw, max_rows=200)
    error, rows = "", []
    if not guard.allowed:
        error = guard.reason
    else:
        try:
            rows = _norm_rows(execute_readonly_sql(engine, guard.safe_sql))
        except Exception as exc:
            error = str(exc)[:1000]
    return dict(raw_sql=raw, safe_sql=guard.safe_sql, rows=rows, error=error, executed=not error,
                passed=not error and rows == gold["rows"])


async def run_sql(engine, settings, question, gold):
    raw, meta = await _generate_live_sql(AsyncLLMClient(settings), question)
    return dict(**evaluate_sql(engine, raw, gold), trace=meta)


async def run(args):
    settings = Settings.load()
    group = args.group
    cases = cases_for(group)
    assert len({q["id"] for q in cases}) == len(cases)
    dest = DATA / args.run / group
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        engine = make_engine(f"sqlite:///{(Path(tmp) / 'isolated.db').as_posix()}")
        try:
            dataset = seed_olist_analytics(engine)
            suite = [dict(c, expected=prepare(engine, group, c)) for c in cases]
            fingerprint = hashlib.sha256(json.dumps(suite, sort_keys=True).encode()).hexdigest()
            print(group, len(suite), dataset, fingerprint, flush=True)
            index = dest / "cases.json"
            if args.replay:
                if load(index)["sha256"] != fingerprint:
                    raise ValueError("参考答案已改变")
                for c in suite:
                    r = load(dest / (c["id"]+".json"))
                    if r["sha256"] != fingerprint or r["id"] != c["id"]:
                        raise ValueError(c["id"])
                    if group == "sql":
                        replay = evaluate_sql(engine, r["raw_sql"], c["expected"])
                        if any(r[k] != v for k, v in json.loads(json.dumps(replay)).items()):
                            raise ValueError("执行结果与保存记录不同 " + c["id"])
                print("Verified records and reference answers:", len(suite))
                return
            if args.check:
                return
            if not AsyncLLMClient(settings).is_real_api:
                raise ValueError("需要已配置的真实模型 API")
            manifest = dict(model=settings.llm_model, dataset=dataset, sha256=fingerprint, cases=suite)
            if index.exists() and load(index) != json.loads(json.dumps(manifest)):
                raise ValueError("题集或模型已改变，请使用新的 --run")
            save(index, manifest)
            pending = [c for c in suite if not (dest / (c["id"]+".json")).exists()]
            if not pending:
                return
            retriever = MetricRetriever(embedding_model_path=settings.embedding_model_path) if group=="agent" else None
            sem = asyncio.Semaphore(args.jobs)

            async def one(c):
                async with sem:
                    start = datetime.now(timezone.utc).isoformat()
                    if group == "agent":
                        result = await run_agent(engine, settings, retriever, c["question"])
                    else:
                        result = await run_sql(engine, settings, c["question"], c["expected"])
                    save(dest / (c["id"]+".json"), dict(id=c["id"], started=start, sha256=fingerprint, **result))
                    print(c["id"], result.get("status", result.get("passed")), result["trace"].get("total_tokens"), flush=True)

            await one(pending[0])
            if not args.first_only:
                await asyncio.gather(*(one(c) for c in pending[1:]))
        finally:
            engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=["sql", "agent"])
    parser.add_argument("--run", default="expanded")
    parser.add_argument("--jobs", type=int, choices=range(1, 7), default=4)
    parser.add_argument("--check", action="store_true", help="Only validate the references locally")
    parser.add_argument("--replay", action="store_true", help="Offline verification of reference answers and live SQL outputs")
    parser.add_argument("--first-only", action="store_true", help="Run one pending question for diagnostics")
    asyncio.run(run(parser.parse_args()))
