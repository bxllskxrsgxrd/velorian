import os
import shutil
import tempfile


TEST_DIR = tempfile.mkdtemp(prefix="velorian-tests-")
os.environ.update(
	PYTHON_DOTENV_DISABLED="1",
	APP_ENV="test",
	AI_RECOVERY_HOLD_PATH=f"{TEST_DIR}/recovery/ai.hold",
	AI_PAID_CALLS_ENABLED="true",
	MAX_ACTIVE_GENERATIONS_PER_USER="100",
	MAX_ACTIVE_GENERATIONS="100",
	AUTH_SECRET="test-secret-that-is-long-enough-for-tests",
	DATABASE_URL=f"sqlite:///{TEST_DIR}/test.db",
	UPLOAD_DIR=f"{TEST_DIR}/uploads",
	OBSERVABILITY_LOG_PATH=f"{TEST_DIR}/observability.jsonl",
	GROQ_API_KEY="test-key",
	GEMINI_API_KEY="",
	FILE_STORAGE_DRIVER="local",
	KNOWLEDGE_SEARCH_DRIVER="text",
	S3_ENDPOINT="",
	S3_BUCKET="",
	S3_ACCESS_KEY="",
	S3_SECRET_KEY="",
	AI_PRICING_JSON="{}",
	RATE_LIMIT_REQUESTS="1000",
	MAX_INPUT_TOKENS="100000",
	CHAT_CONTEXT_BUDGET="100000",
	HISTORY_TOKEN_BUDGET="72000",
	MAX_OUTPUT_TOKENS="4096",
	BRANCH_SUMMARY_MAX_OUTPUT_TOKENS="1024",
	BRANCH_SUMMARY_REQUEST_TOKEN_BUDGET="8000",
)

# Never inherit deployment money limits into the isolated unit suite.
os.environ.pop("AI_USER_DAILY_BUDGET_USD", None)
os.environ.pop("AI_APP_DAILY_BUDGET_USD", None)

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import engine


@pytest.fixture(scope="session", autouse=True)
def cleanup_test_files():
	yield
	import asyncio
	from app.core.observability import shutdown_observability_writers
	asyncio.run(shutdown_observability_writers())
	engine.dispose()
	shutil.rmtree(TEST_DIR, ignore_errors=True)


@pytest.fixture
def client():
	with TestClient(app) as test_client:
		csrf = test_client.get("/api/auth/csrf").json()["csrfToken"]
		test_client.headers.update({"X-CSRF-Token": csrf})
		yield test_client


@pytest.fixture
def authenticated_client(client):
	identity = f"user-{os.urandom(5).hex()}"
	response = client.post(
		"/api/auth/register",
		json={"login": identity, "email": f"{identity}@example.com", "password": "strong-password"},
	)
	assert response.status_code == 200
	client.headers.update({"X-CSRF-Token": response.json()["csrfToken"]})
	return client


@pytest.fixture
def synthetic_event_policy(monkeypatch):
	"""Trust only explicit synthetic technical vocabulary used by legacy diagnostic tests."""
	from dataclasses import replace
	from app.core import observability
	from app.core import event_catalog as catalog
	policy_factory = observability._event_policy
	trusted_identifiers = {"local-correlation", "run", "corr", "same-run", "shared-correlation",
		"rotation-correlation", "safe-run-id", "log-fault"}
	def trust(*identifiers):
		trusted_identifiers.update(identifiers)
	def policy():
		original = policy_factory()
		return replace(original, models=original.models | {"test-model", "provider-model", "usage-model", "unknown-model"},
			prompt_versions=original.prompt_versions | {"chat:test"},
			legacy_identifiers=frozenset(trusted_identifiers))
	monkeypatch.setattr(observability, "_event_policy", policy)
	# Unknown production events stay rejected; the rotation probe is registered in the test only.
	spec = catalog.EventSpec("TEST_TECHNICAL_EVENT", "system", frozenset({"ERROR"}), frozenset({"error"}),
		{"provider": catalog.PROVIDER, "model": catalog.FieldRule("model")}, "best_effort", "synthetic_rotation_probe",
		error_codes=frozenset(f"E{n}" for n in range(20)))
	monkeypatch.setattr(catalog, "EVENT_REGISTRY", {**catalog.EVENT_REGISTRY, spec.event_type: spec})
	return trust
