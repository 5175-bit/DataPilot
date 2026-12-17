"""企业指标口径知识库与四路检索对比接口。"""
from __future__ import annotations

from typing import Literal
from fastapi import APIRouter, Depends, Query, Request

from ..auth import current_user
from ..models import User

router = APIRouter(prefix="/api/dictionary", tags=["dictionary"])


@router.get("")
def list_dictionary(request: Request, _user: User = Depends(current_user)):
    r = request.app.state.retriever
    return {"capabilities": r.capabilities(), "chunks": r.list_chunks()}


@router.get("/search")
def search_dictionary(
    request: Request,
    q: str = Query(min_length=1, max_length=300),
    method: Literal["bm25", "dense", "hybrid", "rerank"] = Query(default="rerank"),
    domain: str | None = Query(default=None),
    k: int = Query(default=4, ge=1, le=8),
    _user: User = Depends(current_user),
):
    hits = request.app.state.retriever.search(q, k=k, method=method, domain=domain)
    return {"query": q, "method": method, "domain": domain, "hits": hits}
