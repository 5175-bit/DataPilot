"""FastAPI lifecycle helpers shared by chat streams and approval continuations."""
from contextlib import contextmanager

from fastapi import HTTPException, Request

from ..agent.graph import DataPilotGraph


def graph_for(request: Request) -> DataPilotGraph:
    app = request.app.state
    if app.graph.settings is app.settings:
        return app.graph
    # An in-process settings replacement must not keep the previous model configuration.
    return DataPilotGraph(app.engine, app.settings, app.retriever)


@contextmanager
def session_slot(request: Request, session_id: str | None):
    """Single-process, event-loop-local reservation, released also on SSE cancellation."""
    if not session_id:
        yield
        return
    active = request.app.state.active_sessions
    if session_id in active:
        raise HTTPException(status_code=409, detail="此会话正在分析中，请等待本轮完成或另开会话。")
    active.add(session_id)
    try:
        yield
    finally:
        active.discard(session_id)
