"""检索基准与云端问答使用同一份题目。"""
from collections import Counter, defaultdict
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import re
import unicodedata

DATA = Path(__file__).resolve().parents[1] / "data" / "evaluation"
SPLITS = {"golden": "回归集", "dev": "开发集", "unseen": "未见集"}
TYPES = ("术语直问", "同义改写", "日常口语", "隐含意图", "干扰信息", "边界条件")


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def embedding_metadata(retriever, require_dense=False):
    if not retriever.capabilities()["dense_available"]:
        if require_dense:
            raise SystemExit("评测要求向量检索，请先运行 scripts/prepare_embedding.py 或配置模型路径。")
        return None
    path = retriever.embedding_model_path
    manifest = path / "datapilot_model.json"
    info = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {"model": path.name}
    weights = path / "model.safetensors"
    if weights.is_file():
        checksum = sha256()
        with weights.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                checksum.update(chunk)
        if info.get("sha256", checksum.hexdigest()) != checksum.hexdigest():
            raise ValueError("模型权重与本地版本清单不一致，请检查模型目录。")
        info["sha256"] = checksum.hexdigest()
    info["packages"] = {pkg: version(pkg) for pkg in ("sentence-transformers", "transformers", "torch")}
    print("向量模型", info["model"], flush=True)
    return info


def load_cases(doc_ids, split="all", directory=DATA):
    suites = {}
    seen_ids, seen_queries = set(), set()
    for name in SPLITS if split == "all" else [split]:
        cases = json.loads((directory / f"rag_{name}.json").read_text(encoding="utf-8"))
        if not cases:
            raise ValueError(f"空题集 {name}")
        for case in cases:
            cid, kind, targets = case["id"], case["question_type"], case["expected"]
            key = re.sub(r"\W+", "", unicodedata.normalize("NFKC", case["query"]).casefold())
            if not key or not cid or cid in seen_ids or key in seen_queries:
                raise ValueError(f"空或重复题目 {cid}")
            seen_ids.add(cid)
            seen_queries.add(key)
            if not targets or not set(targets) <= doc_ids or len(set(targets)) != len(targets):
                raise ValueError(f"目标文档无效 {cid}")
            if kind not in (*TYPES, "多文档"):
                raise ValueError(f"未知题型 {cid}")
            if name == "unseen" or "answer" in case:
                answer = case.get("answer")
                if not case.get("unit") or not (
                    answer in ("是", "否") if case["unit"] == "是/否" else type(answer) in (int, float)
                ):
                    raise ValueError(f"缺失或无效的标准答案 {cid}")
        if name == "unseen":
            counts = Counter((c["expected"][0], c["question_type"]) for c in cases)
            if (any(len(c["expected"]) != 1 for c in cases)
                    or set(counts) != {(doc, t) for doc in doc_ids for t in TYPES}
                    or len(set(counts.values())) != 1):
                raise ValueError("未见集须对每份文档均衡覆盖六种问法")
        suites[name] = cases
    return suites


def grouped(rows, summarize):
    groups = defaultdict(list)
    for row in rows:
        groups[row["question_type"]].append(row)
    return {kind: summarize(groups[kind]) for kind in (*TYPES, "多文档") if kind in groups}
