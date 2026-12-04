from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db.seed import seed_data
from app.main import app


@pytest.fixture()
def db_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """每个测试用例一个独立的临时 SQLite，绝不污染 data/aftersales.db。"""
    test_db = tmp_path / "test_aftersales.db"
    # checkpoints.db 也要指到临时目录，否则 lifespan 会在 data/ 下建库
    monkeypatch.setattr(settings, "db_path", str(test_db))
    monkeypatch.setattr(settings, "checkpoint_db_path", str(tmp_path / "test_checkpoints.db"))
    monkeypatch.setattr(settings, "trace_log_path", str(tmp_path / "agent_calls.jsonl"))
    return test_db


@pytest.fixture()
def client(db_file: Path) -> TestClient:
    seed_data(db_file)
    with TestClient(app) as tc:
        yield tc
