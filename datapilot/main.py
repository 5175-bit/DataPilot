"""DataPilot FastAPI 应用入口。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlmodel import Session, select

from .agent.graph import DataPilotGraph
from .db import init_db, make_engine
from .models import User
from .rag.retriever import MetricRetriever
from .routers import approvals, auth, chat, dictionary, schema, traces
from .settings import ROOT, Settings


def create_app(database_url: str | None = None, auto_seed: bool = True) -> FastAPI:
    settings = Settings.load(database_url)
    engine = make_engine(settings.database_url)
    retriever = MetricRetriever(embedding_model_path=settings.embedding_model_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(engine)
        if auto_seed:
            with Session(engine) as db:
                if db.exec(select(User)).first() is None:
                    from scripts.prepare_olist import seed_olist_analytics

                    seed_olist_analytics(engine)
        _app.state.active_sessions = set()
        graph = DataPilotGraph(engine, settings, retriever)
        async with graph.runtime.open():
            _app.state.graph = graph
            await graph.runtime.restore_pending_retries()
            yield

    app = FastAPI(
        title="DataPilot · 假设驱动自主数据分析 Agent",
        version="1.0.0",
        description="查询 Olist 电商数据、检索指标口径、检验假设并审批敏感明细导出。",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.retriever = retriever

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(Exception)
    async def global_error_handler(_req: Request, exc: Exception):
        return JSONResponse(status_code=500, content={"detail": "服务端内部错误", "error_type": type(exc).__name__})

    @app.get("/health", tags=["system"])
    def health():
        try:
            with engine.connect() as conn:
                orders = int(conn.execute(text("SELECT COUNT(*) FROM orders")).scalar_one())
            return {"status": "ok", "app": "DataPilot", "orders": orders, "llm_mode": settings.llm_mode, "metrics_count": len(retriever.chunks)}
        except Exception:
            return JSONResponse(status_code=503, content={"status": "unavailable"})

    app.include_router(auth.router)
    app.include_router(schema.router)
    app.include_router(dictionary.router)
    app.include_router(chat.router)
    app.include_router(approvals.router)
    app.include_router(traces.router)

    web_dir = ROOT / "web"
    if web_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(web_dir / "index.html")

    return app


app = create_app()
