"""数据库连接、会话管理与只读查询。"""
from __future__ import annotations

from collections.abc import Generator
import sqlite3
from time import monotonic
from typing import Any

from fastapi import Request
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout
from sqlmodel import Session, SQLModel, create_engine

from . import models  # noqa: F401


def is_transient_query_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, PoolTimeout, ConnectionError)):
        return True
    if isinstance(exc, DBAPIError) and exc.connection_invalidated:
        return True
    cause = exc.orig if isinstance(exc, DBAPIError) else exc
    sqlstate = getattr(cause, "sqlstate", None) or ""
    sqlite_code = getattr(cause, "sqlite_errorcode", 0) or 0
    return (
        sqlstate.startswith("08")
        or sqlstate in {"40001", "40P01", "55P03", "57014"}
        or (sqlite_code & 0xff) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    )


def make_engine(database_url: str):
    connect_args = {"check_same_thread": False, "timeout": 30} if database_url.startswith("sqlite") else {}
    engine = create_engine(database_url, echo=False, connect_args=connect_args, pool_pre_ping=True)

    if database_url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def init_db(engine) -> None:
    SQLModel.metadata.create_all(engine)


def get_session(request: Request) -> Generator[Session, None, None]:
    with Session(request.app.state.engine) as session:
        yield session


def execute_readonly_sql(
    engine, safe_sql: str, params: dict[str, Any] | None = None, *, timeout_sec: float = 10.0,
) -> list[dict[str, Any]]:
    """在数据库级只读保护下执行已通过 SQLGlot AST 审核的 SELECT 语句。"""
    dialect = engine.dialect.name
    with engine.connect() as conn:
        if dialect == "sqlite":
            # SQLite's connection timeout only covers locking. Stop CPU-bound statements too.
            driver = conn.connection.driver_connection
            deadline = monotonic() + timeout_sec
            conn.exec_driver_sql("PRAGMA query_only = ON")
            try:
                driver.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
                rows = conn.execute(text(safe_sql), params or {}).mappings().all()
                return [dict(r) for r in rows]
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                    raise TimeoutError("只读查询超过执行时限。") from exc
                raise
            finally:
                driver.set_progress_handler(None, 0)
                conn.exec_driver_sql("PRAGMA query_only = OFF")
        else:
            # PostgreSQL 只读事务与超时保护
            with conn.begin():
                conn.execute(text("SET LOCAL transaction_read_only = ON"))
                conn.execute(text("SELECT set_config('statement_timeout', :ms, true)"),
                             {"ms": str(max(1, int(timeout_sec * 1000)))})
                rows = conn.execute(text(safe_sql), params or {}).mappings().all()
                return [dict(r) for r in rows]
