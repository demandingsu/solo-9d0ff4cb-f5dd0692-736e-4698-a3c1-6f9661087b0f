"""pytest 公共夹具：每个用例一个全新的临时 SQLite 库 + TestClient。"""

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import app  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "printing-test.db"
    monkeypatch.setenv("PRINTING_DB", str(db_file))
    # 确保任何默认路径缓存都不影响
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def loose_map(client):
    def _map():
        data = client.get("/api/loose").json()["items"]
        return {(i["char"], i["size"]): i["count"] for i in data}

    return _map


def page_by_code(batch: dict, code: str) -> dict:
    return next(p for p in batch["pages"] if p["code"] == code)


def usage_items(page: dict) -> list[dict]:
    return [{"char": u["char"], "size": u["size"], "count": u["count"]} for u in page["usage"]]
