"""pytest 夹具：每个测试用例使用独立临时 SQLite 数据库并在结束后释放连接句柄。"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from datapilot.main import create_app
from scripts.prepare_olist import seed_olist_analytics


@pytest.fixture()
def client(tmp_path: Path):
    os.environ["DATAPILOT_LLM_MODE"] = "mock"
    db_url = f"sqlite:///{(tmp_path / 'test_dp.db').as_posix()}"
    app = create_app(database_url=db_url, auto_seed=False)
    seed_olist_analytics(app.state.engine)
    with TestClient(app) as c:
        yield c
    app.state.engine.dispose()


def login_headers(client: TestClient, username: str, password: str = "DataPilot123!") -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}
