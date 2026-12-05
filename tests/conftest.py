"""pytest 公共夹具：每个测试用独立 SQLite 文件 + FastAPI TestClient。"""

from __future__ import annotations

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "selfcheck_signs.db"
    monkeypatch.setenv("SIGN_DB_PATH", str(db_file))

    from fastapi.testclient import TestClient

    from app import coordinator, storage
    from app.main import app

    # 每个用例使用干净的同图合并注册表与计数，避免单例跨用例串扰。
    coordinator.coordinator.reset()
    storage.init_db()
    with TestClient(app) as test_client:
        yield test_client
    coordinator.coordinator.reset()
