"""口径检索评测。仅运行本地检索，云端答题见 eval_rag_cloud.py。"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from datapilot.rag.retriever import MetricRetriever
from datapilot.settings import Settings
from scripts.rag_cases import DATA, SPLITS, digest, embedding_metadata, grouped, load_cases


def summarize(details: list[dict], k: int = 3) -> dict:
    n = len(details)
    hits = sum(d["hit"] for d in details)
    return {
        "cases": n, "hits": hits, f"hit_rate@{k}": round(hits / n, 4),
        f"mrr@{k}": round(sum(1 / d["rank"] for d in details if d["rank"]) / n, 4),
        "missed_ids": [d["id"] for d in details if not d["hit"]],
    }


def eval_method(retriever: MetricRetriever, cases: list[dict], method: str, k: int = 3) -> dict:
    details = []
    for case in cases:
        hits = retriever.search(case["query"], k=k, method=method)
        ids = [h["id"] for h in hits]
        rank = next((i for i, doc in enumerate(ids, 1) if doc in case["expected"]), None)
        details.append({
            "id": case["id"], "query": case["query"], "expected": case["expected"],
            "question_type": case["question_type"], "retrieved": ids,
            "hit": rank is not None, "rank": rank, "rr": round(1 / rank, 4) if rank else 0.0,
        })
    return {"method": method, **summarize(details, k),
            "by_type": grouped(details, lambda rows: summarize(rows, k)), "details": details}


def run_suite(retriever: MetricRetriever, cases: list[dict], title: str) -> dict:
    print(f"\n=== {title}（共 {len(cases)} 题）===")
    dense = retriever.capabilities()["dense_available"]
    methods = ["bm25", "dense", "hybrid", "rerank"] if dense else ["bm25", "hybrid", "rerank"]
    results = {m: eval_method(retriever, cases, m) for m in methods}
    print("各列为 Hit Rate@3 / MRR@3")
    print("题型", *methods, sep="\t\t")
    for label in ["整体", *results["bm25"]["by_type"]]:
        rows = [r if label == "整体" else r["by_type"][label] for r in results.values()]
        print(f"{label} ({rows[0]['cases']})",
              *(f"{r['hit_rate@3']:.4f} / {r['mrr@3']:.4f}" for r in rows), sep="\t")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=["all", *SPLITS], default="all")
    parser.add_argument("--require-dense", action="store_true", help="没有向量模型时停止，避免误用降级结果")
    args = parser.parse_args()
    settings = Settings.load()
    retriever = MetricRetriever(embedding_model_path=settings.embedding_model_path)
    doc_ids = {doc.id for doc in retriever.chunks}
    suites = load_cases(doc_ids, args.split)
    capabilities = retriever.capabilities()
    channels = ["bm25_raw", "bm25_expanded"]
    if capabilities["dense_available"]:
        channels.append("dense")
    else:
        print("未配置本地向量模型。跳过 dense，hybrid 与 rerank 只融合原始和扩展 BM25。")
    report = {"capabilities": capabilities, "fusion_channels": channels, "datasets": {},
              "embedding": embedding_metadata(retriever, args.require_dense)}
    for name, cases in suites.items():
        coverage = Counter(doc for case in cases for doc in case["expected"])
        report["datasets"][name] = {
            "cases": len(cases), "sha256": digest(cases),
            "document_counts": {doc: coverage[doc] for doc in sorted(doc_ids)},
            "question_types": dict(Counter(c["question_type"] for c in cases)),
        }
        key = "results" if name == "golden" else name + "_results"
        report[key] = run_suite(retriever, cases, SPLITS[name])
    out = DATA / ("rag_report.json" if args.split == "all" else f"rag_report_{args.split}.json")
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n报告已保存至 {out}")


if __name__ == "__main__":
    main()
