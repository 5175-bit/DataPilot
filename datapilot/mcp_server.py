"""通过 MCP 标准输入输出提供表结构、指标检索和只读查询。"""
from __future__ import annotations

import json
import sys
from typing import Any

from .db import execute_readonly_sql, init_db, make_engine
from .governance.sql_guard import ALLOWED_TABLES, validate_and_rewrite_sql
from .rag.retriever import MetricRetriever
from .settings import Settings

MCP_TOOLS = [
    {
        "name": "inspect_olist_schema",
        "description": "读取授权的 Olist 9 张经营分析表名与说明。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "search_metric_dictionary",
        "description": "使用 Hybrid+Rerank 检索企业统一指标口径字典与数据缺失边界。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "k": {"type": "integer", "minimum": 1, "maximum": 6, "default": 3},
            },
            "required": ["query"],
        },
    },
    {
        "name": "execute_governed_sql",
        "description": "在 SQLGlot AST 安全白名单与只读事务保护下执行单条 SELECT 查询。",
        "inputSchema": {
            "type": "object",
            "properties": {"sql": {"type": "string"}},
            "required": ["sql"],
        },
    },
]


class DataPilotMCPServer:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings.load()
        self.engine = make_engine(self.settings.database_url)
        init_db(self.engine)
        self.retriever = MetricRetriever(embedding_model_path=self.settings.embedding_model_path)

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "notifications/initialized":
            return None
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "datapilot-mcp", "version": "1.0.0"}}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
        if method == "tools/call":
            try:
                out = self._call(params.get("name", ""), params.get("arguments") or {})
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str)}], "isError": False}}
            except Exception as exc:
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}

    def _call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "inspect_olist_schema":
            return {"allowed_tables": sorted(ALLOWED_TABLES)}
        if name == "search_metric_dictionary":
            q = str(args.get("query", "")).strip()
            if not q:
                raise ValueError("query is required")
            return {"hits": self.retriever.search(q, k=int(args.get("k", 3)), method="rerank")}
        if name == "execute_governed_sql":
            guard = validate_and_rewrite_sql(str(args.get("sql", "")), max_rows=self.settings.sql_max_rows, allow_pii_export=False)
            if not guard.allowed:
                raise ValueError(guard.reason)
            rows = execute_readonly_sql(self.engine, guard.safe_sql)
            return {"safe_sql": guard.safe_sql, "row_count": len(rows), "rows": rows[:50]}
        raise ValueError(f"Unknown tool: {name}")

    def serve_stdio(self) -> None:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                err_resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
                sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue
            resp = self.handle_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    DataPilotMCPServer().serve_stdio()
