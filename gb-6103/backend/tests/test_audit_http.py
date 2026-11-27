"""/audit 游标分页与迁移台账接口的 HTTP 层测试（SQLite + 真实鉴权依赖）。"""
import os
import tempfile
from datetime import datetime, timezone

import jwt
from fastapi.testclient import TestClient
from sqlalchemy import insert

_FD, _DB_PATH = tempfile.mkstemp(suffix="-http.db")
os.close(_FD)
os.environ["DATABASE_URL"] = f"sqlite:///{_DB_PATH}"
os.environ["JWT_SECRET"] = "test-secret"
os.environ["DEMO_PASSWORD"] = "x"
os.environ["SEED_DEMO"] = "false"
os.environ["REDIS_URL"] = "redis://localhost:6379/0"

from migrations import v001_workbench, v002_audit_partition  # noqa: E402
from src.config.resources import engine  # noqa: E402
from src.main import app  # noqa: E402
from src.models.audit import audit  # noqa: E402


def _ts(year, month, day=15):
    return int(datetime(year, month, day, 10, tzinfo=timezone.utc).timestamp())


def _token():
    return jwt.encode({"sub": "viewer", "role": "viewer",
                       "exp": datetime(2030, 1, 1, tzinfo=timezone.utc)},
                      "test-secret", algorithm="HS256")


def _reset_db():
    from sqlalchemy import text
    with engine.begin() as db:
        for name in ("audit_events_part", "audit_migration_state", "audit_events"):
            db.execute(text(f"DROP VIEW IF EXISTS {name}")) if name == "audit_events_part" else db.execute(text(f"DROP TABLE IF EXISTS {name}"))
        # 月分表
        for row in db.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'audit_events_part_%'"
        )).fetchall():
            db.execute(text(f"DROP TABLE IF EXISTS {row[0]}"))
        v001_workbench.upgrade(db)
        v002_audit_partition.upgrade(db)


def _seed(n):
    with engine.begin() as db:
        for i in range(n):
            db.execute(insert(audit).values(
                action="create_case", actor="viewer", entity="case",
                entity_id=i, created_at=_ts(2026, 11, 1 + (i % 27))))


def test_audit_walks_to_earliest_via_cursor_header():
    _reset_db()
    _seed(13)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {_token()}"}

    r = client.get("/audit?limit=5", headers=headers)
    assert r.status_code == 200
    first = [row["id"] for row in r.json()]
    assert first == list(range(13, 8, -1))
    cursor = r.headers.get("X-Next-Cursor")
    assert cursor

    seen = list(first)
    while cursor:
        r = client.get(f"/audit?limit=5&cursor={cursor}", headers=headers)
        assert r.status_code == 200
        page = [row["id"] for row in r.json()]
        assert all(a > b for a, b in zip(seen[-1:], page[:1])) or not page
        seen.extend(page)
        cursor = r.headers.get("X-Next-Cursor")

    assert seen == list(range(13, 0, -1))
    assert len(seen) == len(set(seen))
    assert "X-Next-Cursor" not in r.headers


def test_audit_requires_auth_and_validates_cursor():
    _reset_db()
    _seed(3)
    client = TestClient(app)
    assert client.get("/audit").status_code == 401

    r = client.get("/audit?cursor=bogus", headers={"Authorization": f"Bearer {_token()}"})
    assert r.status_code == 400


def test_migration_status_endpoint():
    _reset_db()
    _seed(6)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {_token()}"}
    r = client.get("/audit/migration", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["phase"] == "not_started"
    assert body["last_id"] == 0
