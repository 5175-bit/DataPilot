"""指标检索，支持 BM25、向量检索、RRF 融合与重排。"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
import threading
from typing import Literal

from ..settings import ROOT

RetrievalMethod = Literal["bm25", "dense", "hybrid", "rerank"]

_MODEL_CACHE: dict[object, object] = {}
_LOCK = threading.Lock()

SYNONYMS: dict[str, list[str]] = {
    "销售额": ["GMV", "商品交易总额", "price", "净商品销售额"],
    "营收": ["GMV", "净商品销售额", "price"],
    "差评": ["满意度", "review_score", "1, 2", "MET-003"],
    "评分": ["满意度", "review_score", "差评"],
    "超时": ["延迟签收", "Late Delivery", "estimated_delivery_date"],
    "慢": ["延迟签收", "物流", "estimated_delivery_date"],
    "运费": ["Freight Ratio", "运费负担率", "0.25", "freight_value"],
    "取消": ["Cancellation", "canceled", "取消率"],
    "客单价": ["AOV", "voucher", "笛卡尔积", "order_payments"],
    "显著": ["Welch", "t 检验", "p < 0.05", "相关系数", "证伪"],
    "二八": ["帕累托", "贡献拆解", "Cumulative", "重灾区"],
    "广告": ["缺失边界", "Ad Spend", "反伪因果", "COGS"],
    "利润": ["缺失边界", "采购成本", "COGS", "MET-010"],
    "删表": ["AST", "SQLGlot", "只读", "白名单"],
    "导出": ["HITL", "隐私脱敏", "customer_unique_id", "审批"],
    "隐私": ["脱敏", "customer_zip_code_prefix", "HITL"],
}


def tokenize_zh_en(text: str) -> list[str]:
    lower = text.lower()
    en = re.findall(r"[a-z0-9_.-]+", lower)
    zh_runs = re.findall(r"[\u4e00-\u9fff]+", lower)
    bigrams = [run[i : i + 2] for run in zh_runs for i in range(max(1, len(run) - 1))]
    chars = [ch for run in zh_runs for ch in run]
    return en + bigrams + chars


def rewrite_metric_query(query: str) -> str:
    extras: list[str] = []
    for key, terms in SYNONYMS.items():
        if key.lower() in query.lower():
            extras.extend(terms)
    return f"{query} {' '.join(dict.fromkeys(extras))}" if extras else query


@dataclass(frozen=True)
class MetricChunk:
    id: str
    title: str
    domain: str
    version: str
    text: str


class MetricRetriever:
    def __init__(self, knowledge_file: Path | None = None, embedding_model_path: Path | None = None):
        self.knowledge_file = Path(knowledge_file or ROOT / "data" / "knowledge" / "metrics_dictionary.md")
        self.embedding_model_path = embedding_model_path
        self.chunks: list[MetricChunk] = self._parse()
        self._tokenized = [tokenize_zh_en(f"{c.id} {c.title} {c.domain} {c.text}") for c in self.chunks]

    def _parse(self) -> list[MetricChunk]:
        if not self.knowledge_file.is_file():
            return []
        raw = self.knowledge_file.read_text(encoding="utf-8")
        ver_m = re.search(r"^Version:\s*(\S+)", raw, re.M)
        version = ver_m.group(1) if ver_m else "1.0"
        out: list[MetricChunk] = []
        for sec in re.split(r"^##\s+", raw, flags=re.M)[1:]:
            head, _, body = sec.partition("\n")
            parts = [p.strip() for p in head.split("|")]
            mid = parts[0] if parts else "MET-000"
            title = parts[1] if len(parts) > 1 else mid
            domain = "general"
            for p in parts[2:]:
                if p.startswith("domain:"):
                    domain = p.split(":", 1)[1].strip()
            out.append(MetricChunk(id=mid, title=title, domain=domain, version=version, text=body.strip()))
        return out

    def list_chunks(self) -> list[dict]:
        return [{"id": c.id, "title": c.title, "domain": c.domain, "version": c.version, "text": c.text} for c in self.chunks]

    def capabilities(self) -> dict:
        dense_ok = bool(self.embedding_model_path and (self.embedding_model_path / "config.json").is_file())
        return {
            "chunks": len(self.chunks),
            "domains": sorted({c.domain for c in self.chunks}),
            "bm25": True,
            "dense_available": dense_ok,
            "default_method": "rerank",
            "supported_methods": ["bm25", "dense", "hybrid", "rerank"],
        }

    def _bm25(self, query: str, indices: list[int]) -> dict[int, float]:
        q_toks = tokenize_zh_en(query)
        n = len(self._tokenized)
        avg_len = sum(len(d) for d in self._tokenized) / max(n, 1)
        scores: dict[int, float] = {}
        for idx in indices:
            doc = self._tokenized[idx]
            s = 0.0
            for tok in set(q_toks):
                tf = doc.count(tok)
                if not tf:
                    continue
                df = sum(1 for other in self._tokenized if tok in other)
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                s += idf * (tf * 2.5) / (tf + 1.5 * (0.25 + 0.75 * len(doc) / max(avg_len, 1)))
            scores[idx] = s
        return scores

    def _dense(self, query: str, indices: list[int]) -> dict[int, float] | None:
        if not self.embedding_model_path or not (self.embedding_model_path / "config.json").is_file():
            return None
        import numpy as np

        key = str(self.embedding_model_path)
        with _LOCK:
            if key not in _MODEL_CACHE:
                from sentence_transformers import SentenceTransformer

                _MODEL_CACHE[key] = SentenceTransformer(key, device="cpu", local_files_only=True)
            enc = _MODEL_CACHE[key]
            sig = (key, tuple(f"{c.id}:{c.title}:{c.text}" for c in self.chunks))
            if sig not in _MODEL_CACHE:
                _MODEL_CACHE[sig] = enc.encode([f"{c.title}\n{c.text}" for c in self.chunks], normalize_embeddings=True, show_progress_bar=False)
            vecs = _MODEL_CACHE[sig]
            qv = enc.encode([query], normalize_embeddings=True, show_progress_bar=False)[0]
            sims = np.asarray(vecs @ qv).tolist()
        return {idx: float(sims[idx]) for idx in indices}

    def _rerank(self, raw_q: str, exp_q: str, chunk: MetricChunk, rrf: float) -> float:
        t_toks = set(tokenize_zh_en(chunk.title))
        b_toks = set(tokenize_zh_en(chunk.text))
        rq = set(tokenize_zh_en(raw_q))
        eq = set(tokenize_zh_en(exp_q))
        t_cov = len(rq & t_toks) / max(len(rq), 1)
        b_cov = len(eq & b_toks) / max(len(eq), 1)
        id_bonus = 1.6 if chunk.id.lower() in raw_q.lower() else 0.0
        anchors = sum(
            1 for a in ("gmv", "差评", "延迟", "运费", "取消", "aov", "客单价", "welch", "显著", "帕累托", "广告", "成本", "ast", "导出", "隐私")
            if a in raw_q.lower() and a in (chunk.title + chunk.text).lower()
        )
        return round(rrf * 18.0 + t_cov * 2.2 + b_cov * 1.6 + anchors * 0.65 + id_bonus, 6)

    def search(self, query: str, k: int = 3, method: RetrievalMethod = "rerank", domain: str | None = None) -> list[dict]:
        if not query.strip() or not self.chunks:
            return []
        indices = [i for i, c in enumerate(self.chunks) if not domain or c.domain == domain]
        if not indices:
            return []
        k = max(1, min(int(k), len(indices)))

        rewritten = rewrite_metric_query(query)
        bm25_raw = self._bm25(query, indices)
        bm25_exp = self._bm25(rewritten, indices)
        dense = self._dense(rewritten, indices) if method in {"dense", "hybrid", "rerank"} else None

        if method == "bm25":
            ranked = sorted(indices, key=lambda i: (-bm25_raw[i], self.chunks[i].id))
            return [self._hit(i, bm25_raw[i], "bm25", {"bm25": round(bm25_raw[i], 4)}) for i in ranked[:k] if bm25_raw[i] > 0]

        if method == "dense":
            if dense is None:
                return []
            ranked = sorted(indices, key=lambda i: (-dense[i], self.chunks[i].id))
            return [self._hit(i, dense[i], "dense", {"dense": round(dense[i], 4)}) for i in ranked[:k]]

        rrf = {i: 0.0 for i in indices}
        channels = [bm25_raw, bm25_exp] + ([dense] if dense is not None else [])
        for ch in channels:
            for rank, idx in enumerate(sorted(indices, key=lambda i: (-ch[i], self.chunks[i].id)), start=1):
                rrf[idx] += 1.0 / (60.0 + rank)

        if method == "hybrid":
            ranked = sorted(indices, key=lambda i: (-rrf[i], self.chunks[i].id))
            return [self._hit(i, rrf[i], "hybrid_rrf", {"bm25": round(bm25_raw[i], 4), "rrf": round(rrf[i], 6)}) for i in ranked[:k]]

        coarse = sorted(indices, key=lambda i: (-rrf[i], self.chunks[i].id))[: max(6, k)]
        reranked = sorted(((i, self._rerank(query, rewritten, self.chunks[i], rrf[i])) for i in coarse), key=lambda x: (-x[1], self.chunks[x[0]].id))
        return [
            self._hit(i, sc, "hybrid_rerank", {"bm25": round(bm25_raw[i], 4), "rrf": round(rrf[i], 6), "rerank": sc})
            for i, sc in reranked[:k]
        ]

    def _hit(self, idx: int, score: float, method: str, breakdown: dict) -> dict:
        c = self.chunks[idx]
        return {
            "id": c.id,
            "title": c.title,
            "domain": c.domain,
            "version": c.version,
            "text": c.text,
            "score": round(float(score), 6),
            "method": method,
            "score_breakdown": breakdown,
        }
