"""HTTP acceptance of administrative analytics against isolated PostgreSQL only."""
import os
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import func, select
from sqlalchemy.engine import URL

PG = dict(host="127.0.0.1", port=55439, dbname="velorian_integration",
          user="velorian_test", password="velorian_test_only", connect_timeout=5)
SCHEMA = "velorian_admin_it_" + uuid4().hex
TEST_DIR = tempfile.mkdtemp(prefix="velorian-admin-pg-")
os.environ.update(
    PYTHON_DOTENV_DISABLED="1", APP_ENV="test", FILE_STORAGE_DRIVER="local",
    DATABASE_URL=URL.create("postgresql+psycopg", username=PG["user"], password=PG["password"],
        host=PG["host"], port=PG["port"], database=PG["dbname"],
        query={"options": f"-csearch_path={SCHEMA} -clock_timeout=3000 -cstatement_timeout=15000"}).render_as_string(hide_password=False),
    GROQ_API_KEY="integration-test-only", GEMINI_API_KEY="",
    AUTH_SECRET="isolated-admin-test-secret-only", COOKIE_SECURE="false",
    ALLOW_REGISTRATION="true", ENABLE_VISION="false", RATE_LIMIT_REQUESTS="10000",
    OBSERVABILITY_LOG_PATH=f"{TEST_DIR}/observability.jsonl", UPLOAD_DIR=f"{TEST_DIR}/uploads",
    AI_PRICING_JSON="{}",
)

from app.auth import profile
from app.auth.auth import COOKIE_NAME, create_session_token, hash_password
from app.auth.roles import UserRole
from app.core.database import SessionLocal, engine
from app.core.models import AIUsageEvent, ActivityEvent, User
from app.main import app


@pytest.fixture(scope="module")
def client():
    assert engine.dialect.name == "postgresql"
    try:
        with psycopg.connect(**PG) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(SCHEMA)))
        with TestClient(app) as test_client:
            yield test_client
    finally:
        engine.dispose()
        with psycopg.connect(**PG) as connection:
            connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(SCHEMA)))
        shutil.rmtree(TEST_DIR, ignore_errors=True)


def identity(role: UserRole = UserRole.USER):
    marker = uuid4().hex[:10]
    with SessionLocal() as db:
        user = User(login=f"pg-admin-{marker}", email=f"{marker}@example.com",
                    password_hash=hash_password("test-only-password"), role=role)
        db.add(user)
        db.commit()
        return user.id


def session(client, user_id):
    client.cookies.set(COOKIE_NAME, create_session_token(user_id))


def test_postgres_admin_analytics_contracts(client, monkeypatch):
    admin, owner, target, empty = identity(UserRole.ADMIN), identity(UserRole.OWNER), identity(), identity()
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(profile, "utc_now", lambda: now)
    boundary = now - timedelta(days=7)
    with SessionLocal() as db:
        for event_id, user_id, moment, provider, status, cost, tokens in [
            ("aaa", target, boundary, "groq", "success", Decimal("0.12"), 9),
            ("bbb", target, boundary, "groq", "error", None, None),
            ("ccc", None, now, "gemini", "cancelled", Decimal("0.03"), 3),
            ("ddd", target, boundary-timedelta(microseconds=1), "old", "success", Decimal("2"), 99),
        ]:
            db.add(AIUsageEvent(id=event_id, user_id=user_id, correlation_id="same-attempt",
                purpose="chat", task_type="chat", provider=provider, model="m", prompt_version="test",
                status=status, estimated_cost_usd=cost, input_tokens=tokens, output_tokens=tokens,
                cached_tokens=tokens, total_tokens=None if tokens is None else tokens*2,
                latency_ms=1, created_at=moment))
        for event_id, user_id in [("act-a", target), ("act-b", None)]:
            db.add(ActivityEvent(id=event_id, user_id=user_id, event_type="auth.login",
                resource_type="user", resource_id="private-id", status="success",
                correlation_id="private-correlation", created_at=boundary))
        db.commit()
        original_counts = tuple(db.scalar(select(func.count()).select_from(cls)) for cls in (AIUsageEvent, ActivityEvent))
    client.cookies.clear()
    paths = ("/api/admin/usage", "/api/admin/usage/users", "/api/admin/usage/events", "/api/admin/activity")
    for path in paths:
        assert client.get(path).status_code == 401
    session(client, target)
    for path in paths:
        assert client.get(path).status_code == 403
    for actor in (admin, owner):
        session(client, actor)
        for path in paths:
            assert client.get(path).status_code == 200
    session(client, admin)
    params = {"period": "7d"}
    usage = client.get(paths[0], params=params).json()
    assert usage["from"] == boundary.isoformat()
    assert usage["totals"] == dict(requestCount=3, successCount=1, errorCount=1,
        cancelledCount=1, inputTokens=12, cachedTokens=12, outputTokens=12, totalTokens=24,
        knownCostUsd="0.15000000", unknownCostCount=1, unknownTokenCount=1)
    assert sum(group["requestCount"] for group in usage["models"]) == 3
    assert {group["purpose"] for group in usage["purposes"]} == {"chat"}
    assert client.get(paths[0], params=dict(params, userId=target, status="error")).json()["totals"]["totalTokens"] is None
    for key, value, count in (("provider", "groq", 2), ("model", "m", 3),
                              ("purpose", "chat", 3), ("status", "error", 1)):
        filtered = dict(params, **{key: value})
        assert client.get(paths[0], params=filtered).json()["totals"]["requestCount"] == count
        assert client.get(paths[2], params=filtered).json()["total"] == count
        assert sum(row["totals"]["requestCount"] for row in client.get(paths[1], params=filtered).json()["users"]) == count
    users = client.get(paths[1], params=dict(params, pageSize=1)).json()
    next_users = client.get(paths[1], params=dict(params, pageSize=1, page=2)).json()
    assert users["total"] == next_users["total"] == 2
    assert users["users"][0]["user"]["id"] == target
    assert users["users"][0]["totals"]["requestCount"] == 2
    assert next_users["users"][0]["user"] is None
    page1 = client.get(paths[2], params=dict(params, userId=target, pageSize=1)).json()
    page2 = client.get(paths[2], params=dict(params, userId=target, pageSize=1, page=2)).json()
    assert (page1["total"], page2["total"]) == (2, 2)
    assert [page1["events"][0]["id"], page2["events"][0]["id"]] == ["bbb", "aaa"]
    assert page1["events"][0]["totalTokens"] is None
    assert client.get(paths[3], params=dict(params, eventType="auth.login")).json()["total"] == 2
    assert client.get(paths[3], params=dict(params, userId=target, eventType="auth.login")).json()["total"] == 1
    assert client.get(paths[3], params=dict(params, eventType="unrelated.event")).json()["total"] == 0
    for path in paths:
        response = client.get(path, params={"userId":"nonexistent"})
        assert response.status_code == 404 and response.json()["error"]["code"] == "USER_NOT_FOUND"
        assert client.get(path, params={"userId":empty}).status_code == 200
    assert client.get(paths[0], params={"userId":empty}).json()["totals"]["requestCount"] == 0
    for path in paths[1:]:
        assert client.get(path, params={"userId":empty}).json()["total"] == 0
        assert client.get(path, params={"pageSize":101}).status_code == 422
    assert client.get(paths[0], params={"period":"all", "userId":target}).json()["totals"]["requestCount"] == 3
    payload = str(client.get(paths[2]).json()) + str(client.get(paths[3]).json())
    assert "private-id" not in payload and "same-attempt" not in payload and "private-correlation" not in payload
    for actor in (admin, owner):
        session(client, actor)
        assert client.get("/api/profile/usage", params={"period":"all", "userId":target}).json()["totals"]["requestCount"] == 0
        assert client.get("/api/profile/usage/events", params={"userId":target}).json()["total"] == 0
        assert client.get("/api/profile/activity", params={"userId":target}).json()["total"] == 0
        assert client.get("/api/profile/security", params={"userId":target}).json()["account"]["id"] == actor
    with SessionLocal() as db:
        assert original_counts == tuple(db.scalar(select(func.count()).select_from(cls)) for cls in (AIUsageEvent, ActivityEvent))
        db.get(User, admin).role = UserRole.USER
        db.commit()
    session(client, admin)
    for path in paths:
        assert client.get(path).status_code == 403
