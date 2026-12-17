"""显式运行云端问答。只发送当题问题、输出格式与实际检索到的三篇口径。"""
import argparse
import asyncio
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from datapilot.llm.client import AsyncLLMClient
from datapilot.rag.retriever import MetricRetriever
from datapilot.settings import Settings
from scripts.rag_cases import DATA, SPLITS, digest, embedding_metadata, grouped, load_cases

SYSTEM = """你是 DataPilot 口径问答助手。只根据所给资料回答本题，可以据题中数字计算。
输出一个 JSON 对象，包含 answer（按指定格式作答）、source（最直接支持答案的单个资料编号）、
reason（不超过60字的口径或算式）。不要用常识猜测企业规则。如果资料不足，answer 填“依据不足”，source 填空字符串。"""


def messages(case, hits):
    unit = case.get("unit")
    fmt = "简短中文回答" if not unit else "只填是或否"
    if unit and unit != "是/否":
        fmt = f"以{unit}为单位，仅填数值，不带单位。百分数填百分号前的数。"
    data = {"问题": case["query"], "答案格式": fmt,
            "资料": [{k: h[k] for k in ("id", "title", "text")} for h in hits]}
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)}]


def grade(case, retrieved, text):
    try:
        obj = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
        if not isinstance(obj, dict) or "answer" not in obj:
            raise ValueError
    except ValueError:
        obj = {"answer": None, "raw": text}
    source = obj.get("source")
    valid = source in retrieved and source in case["expected"]
    row = {**case, "retrieved": retrieved, "response": obj, "source_hit": valid,
           "retrieval_hit": bool(set(retrieved).intersection(case["expected"]))}
    if "answer" in case:
        value, gold = obj["answer"], case["answer"]
        if isinstance(gold, str):
            correct = str(value).strip() == gold
        else:
            try:
                correct = float(str(value).strip().removesuffix(case["unit"])) == gold
            except ValueError:
                correct = False
        row.update(correct=correct, correct_with_source=correct and valid)
    return row


def summary(rows):
    scored = [r for r in rows if "correct" in r]
    correct = sum(r["correct"] for r in scored)
    grounded = sum(r["correct_with_source"] for r in scored)
    return {"cases": len(rows), "scored": len(scored), "correct": correct,
            "accuracy": round(correct / len(scored), 4) if scored else None,
            "correct_with_source": grounded,
            "accuracy_with_source": round(grounded / len(scored), 4) if scored else None,
            "source_hits": sum(r["source_hit"] for r in rows),
            "retrieval_hits": sum(r["retrieval_hit"] for r in rows),
            "total_tokens": sum(r["total_tokens"] for r in rows)}


async def run(split, concurrency, resume, require_dense=False):
    settings = Settings.load()
    llm = AsyncLLMClient(settings)
    if not llm.is_real_api:
        raise SystemExit("未配置云端 API，未调用模拟模型。")
    retriever = MetricRetriever(embedding_model_path=settings.embedding_model_path)
    suites = load_cases({d.id for d in retriever.chunks}, split)
    meta = {"configured_model": settings.llm_model, "method": "rerank", "k": 3,
            "dense_available": retriever.capabilities()["dense_available"],
            "embedding": embedding_metadata(retriever, require_dense),
            "case_hashes": {s: digest(cases) for s, cases in suites.items()}}
    out = DATA / ("rag_cloud_report.json" if split == "all" else f"rag_cloud_{split}.json")
    checkpoint = out.with_suffix(".partial.jsonl")
    if checkpoint.exists() and not resume:
        raise SystemExit("上次评测未完成，可使用 --resume 恢复，或先移走 .partial.jsonl。")
    cache = {}
    if resume and checkpoint.exists():
        for line in checkpoint.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            cache[row["request_hash"]] = row
    requests = {}
    for cases in suites.values():
        for case in cases:
            hits = retriever.search(case["query"], method="rerank", k=3)
            prompt = messages(case, hits)
            key = digest([settings.llm_base_url, settings.llm_model, prompt])
            requests[case["id"]] = (case, hits, prompt, key)

    gate = asyncio.Semaphore(concurrency)
    async def ask(item):
        case, hits, prompt, key = item
        if key not in cache:
            async with gate:
                result = await llm.chat_with_tools(prompt, tools=[], temperature=0.0)
                record = {"request_hash": key, "text": result.content,
                          "total_tokens": result.total_tokens, "latency_ms": result.latency_ms}
                with checkpoint.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
                cache[key] = record
                if len(cache) % 10 == 0:
                    print(f"云端已返回 {len(cache)} / {len(requests)}", flush=True)
        record = cache[key]
        row = grade(case, [h["id"] for h in hits], record["text"])
        return {**row, **{k: record[k] for k in ("total_tokens", "latency_ms", "request_hash")}}

    report = {"meta": meta}
    for name, cases in suites.items():
        details = await asyncio.gather(*(ask(requests[c["id"]]) for c in cases))
        report[name] = {**summary(details), "by_type": grouped(details, summary), "details": details}
        print(SPLITS[name], summary(details), flush=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    checkpoint.unlink(missing_ok=True)
    print(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=[*SPLITS, "all"], required=True)
    parser.add_argument("--require-dense", action="store_true", help="没有向量模型时停止，避免误用降级结果")
    parser.add_argument("--concurrency", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--resume", action="store_true", help="按模型和问题上下文指纹复用中断前的成功响应")
    args = parser.parse_args()
    asyncio.run(run(args.split, args.concurrency, args.resume, args.require_dense))
