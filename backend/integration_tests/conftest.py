"""Real local PostgreSQL/S3 tests. Intentionally outside tests/conftest.py."""
import os
import shutil
import tempfile
import time
from uuid import uuid4

import boto3
import psycopg
from botocore.config import Config
from psycopg import sql
import pytest
from sqlalchemy.engine import URL

SCHEMA = "velorian_it_" + uuid4().hex
BUCKET = "velorian-it-" + uuid4().hex
TEST_DIR = tempfile.mkdtemp(prefix="velorian-integration-")
PG = dict(host="127.0.0.1", port=55439, dbname="velorian_integration",
          user="velorian_test", password="velorian_test_only", connect_timeout=5)
# All destinations and credentials are literal test-only values. Ambient production settings are ignored.
os.environ.update(
    PYTHON_DOTENV_DISABLED="1", APP_ENV="test",
    AI_RECOVERY_HOLD_PATH=f"{TEST_DIR}/recovery/ai.hold",
    DATABASE_URL=URL.create("postgresql+psycopg", username=PG["user"], password=PG["password"],
        host=PG["host"], port=PG["port"], database=PG["dbname"],
        query={"options": f"-csearch_path={SCHEMA} -clock_timeout=3000 -cstatement_timeout=15000"}).render_as_string(hide_password=False),
    FILE_STORAGE_DRIVER="s3", S3_ENDPOINT="http://127.0.0.1:59009",
    S3_REGION="us-east-1", S3_BUCKET=BUCKET, S3_ACCESS_KEY="velorian_test",
    S3_SECRET_KEY="velorian_test_only_s3", GROQ_API_KEY="integration-test-only",
    GEMINI_API_KEY="", AUTH_SECRET="isolated-integration-test-secret-only",
    COOKIE_SECURE="false", ALLOW_REGISTRATION="true", ENABLE_VISION="false",
    RATE_LIMIT_REQUESTS="10000", OBSERVABILITY_LOG_PATH=f"{TEST_DIR}/observability.jsonl",
    UPLOAD_DIR=f"{TEST_DIR}/unused-uploads", AI_PRICING_JSON="{}",
)


@pytest.fixture(scope="session", autouse=True)
def isolated_services():
    s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"],
        region_name="us-east-1", aws_access_key_id="velorian_test",
        aws_secret_access_key="velorian_test_only_s3",
        config=Config(connect_timeout=2, read_timeout=3, retries={"max_attempts": 0}))
    schema_created = bucket_created = False
    try:
        try:
            for attempt in range(20):
                try:
                    with psycopg.connect(**PG) as connection:
                        connection.execute("SELECT 1")
                    s3.list_buckets()
                    break
                except Exception:
                    if attempt == 19:
                        raise
                    time.sleep(0.25)  # Service readiness only. HTTP concurrency uses events.
            with psycopg.connect(**PG) as connection:
                connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(SCHEMA)))
            schema_created = True
            s3.create_bucket(Bucket=BUCKET)
            bucket_created = True
        except Exception as error:
            pytest.fail(f"Real integration services unavailable ({type(error).__name__}). No fallback to SQLite or mocks.")
        yield
    finally:
        from app.core.database import engine
        engine.dispose()
        if bucket_created:
            for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
                objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
                if objects:
                    s3.delete_objects(Bucket=BUCKET, Delete={"Objects": objects})
            s3.delete_bucket(Bucket=BUCKET)
        if schema_created:
            with psycopg.connect(**PG) as connection:
                connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(SCHEMA)))
        s3.close()
        shutil.rmtree(TEST_DIR, ignore_errors=True)


@pytest.fixture
def client(isolated_services):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.database import engine
    from app.documents.storage import S3FileStorage, get_file_storage
    assert engine.dialect.name == "postgresql"
    assert isinstance(get_file_storage(), S3FileStorage)
    with TestClient(app) as test_client:
        csrf = test_client.get("/api/auth/csrf").json()["csrfToken"]
        test_client.headers["X-CSRF-Token"] = csrf
        yield test_client


@pytest.fixture
def authenticated_client(client):
    identity = "integration-" + uuid4().hex
    registered = client.post("/api/auth/register", json={
        "login": identity, "email": f"{identity}@example.com", "password": "integration-password",
    })
    assert registered.status_code == 200
    client.headers["X-CSRF-Token"] = registered.json()["csrfToken"]
    return client
