from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text

from app.core.database import Base
from app.core import models  # noqa: F401 - register the complete schema
from app.core.migrations import MIGRATIONS, run_migrations

from app.core.migrations import (
	_add_user_logins,
	_add_user_roles,
	_create_generation_runs,
	_create_observability_events,
	_create_role_change_audits,
	_add_memory_provenance,
	_create_memory_extraction_runs,
)


@pytest.mark.parametrize("starting_schema", ["new", "before_provenance", "after_provenance"])
def test_cumulative_memory_migrations_preserve_populated_sqlite(tmp_path, starting_schema, monkeypatch):
	engine = create_engine(f"sqlite:///{tmp_path / 'cumulative-memory.db'}")
	ids = {name: str(uuid4()) for name in ("user", "conversation", "message", "run", "memory", "usage")}
	try:
		with engine.begin() as connection:
			Base.metadata.create_all(connection)
			run_migrations(connection)
			if starting_schema != "new":
				connection.execute(text("DROP TABLE memory_extraction_runs"))
				connection.execute(text("DELETE FROM schema_migrations WHERE version = '20261217_02_memory_extraction_runs'"))
			if starting_schema == "before_provenance":
				for column in ("source_message_id", "source_generation_run_id", "source_created_at"):
					connection.execute(text(f"ALTER TABLE structured_memory_items DROP COLUMN {column}"))
				connection.execute(text("DELETE FROM schema_migrations WHERE version = '20261217_01_memory_provenance'"))
			connection.execute(text("INSERT INTO users (id, email, login, password_hash, role, created_at) "
				"VALUES (:id, 'synthetic@example.test', 'synthetic', 'test-only', 'user', CURRENT_TIMESTAMP)"), {"id": ids["user"]})
			connection.execute(text("INSERT INTO conversations (id, user_id, title, created_at, updated_at) "
				"VALUES (:id, :user_id, 'Synthetic', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
				{"id": ids["conversation"], "user_id": ids["user"]})
			connection.execute(text("INSERT INTO messages (id, conversation_id, role, content, status, search_mode, is_active, created_at) "
				"VALUES (:id, :conversation_id, 'user', 'Synthetic', 'done', 'none', 1, CURRENT_TIMESTAMP)"),
				{"id": ids["message"], "conversation_id": ids["conversation"]})
			connection.execute(text("INSERT INTO generation_runs (id, user_id, conversation_id, branch_anchor_message_id, "
				"idempotency_key, status, created_at, updated_at) VALUES (:id, :user_id, :conversation_id, "
				":message_id, 'synthetic-key', 'completed', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
				{"id": ids["run"], "user_id": ids["user"], "conversation_id": ids["conversation"], "message_id": ids["message"]})
			connection.execute(text("INSERT INTO structured_memory_items (id, user_id, category, name, value, created_at, updated_at) "
				"VALUES (:id, :user_id, 'preferences', 'language', :value, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
				{"id": ids["memory"], "user_id": ids["user"], "value": '"ru"'})
			connection.execute(text("INSERT INTO ai_usage_events (id, user_id, conversation_id, purpose, task_type, provider, "
				"model, prompt_version, status, latency_ms, created_at) VALUES (:id, :user_id, :conversation_id, "
				"'chat', 'generation', 'groq', 'mock', 'test', 'success', 1, CURRENT_TIMESTAMP)"),
				{"id": ids["usage"], "user_id": ids["user"], "conversation_id": ids["conversation"]})
		with engine.begin() as connection:
			run_migrations(connection)
			run_migrations(connection)
			assert len(connection.execute(text("SELECT version FROM schema_migrations")).all()) == len(MIGRATIONS)
			assert not connection.execute(text("SELECT generation_run_id FROM memory_extraction_runs")).first()
			for table, key in (("users", "user"), ("conversations", "conversation"), ("messages", "message"),
				("generation_runs", "run"), ("structured_memory_items", "memory"), ("ai_usage_events", "usage")):
				assert connection.scalar(text(f"SELECT id FROM {table} WHERE id = :id"), {"id": ids[key]}) == ids[key]
			assert connection.execute(text("SELECT value, source_message_id, source_generation_run_id, "
				"source_created_at FROM structured_memory_items WHERE id = :id"), {"id": ids["memory"]}).one() == ('"ru"', None, None, None)
			inspector = inspect(connection)
			assert {column["name"] for column in inspector.get_columns("memory_extraction_runs")} == {
				"generation_run_id", "user_id", "status", "created_at", "started_at", "finished_at", "error_code"}
			assert set(inspector.get_pk_constraint("memory_extraction_runs")["constrained_columns"]) == {
				"generation_run_id"}
			assert {fk["referred_table"] for fk in inspector.get_foreign_keys("memory_extraction_runs")} == {
				"generation_runs", "users"}
			assert "ix_memory_extraction_runs_user_id" in {index["name"] for index in inspector.get_indexes("memory_extraction_runs")}
			assert "ck_memory_extraction_runs_status" in {check["name"] for check in inspector.get_check_constraints("memory_extraction_runs")}
			assert {"uq_structured_memory_global_name", "uq_structured_memory_unassigned_name",
				"uq_structured_memory_project_name"} <= {
				index["name"] for index in inspector.get_indexes("structured_memory_items")}
		from app.core import database
		from sqlalchemy.orm import Session
		monkeypatch.setattr(database, "engine", engine)
		database.init_database()
		database.init_database()
		with Session(engine) as session:
			item = session.get(models.StructuredMemoryItem, ids["memory"])
			assert item is not None and item.value == "ru"
			assert item.source_message_id is None and item.source_generation_run_id is None
			assert session.query(models.MemoryExtractionRun).count() == 0
	finally:
		engine.dispose()


def test_memory_provenance_preserves_legacy_rows_and_is_idempotent(tmp_path):
	engine = create_engine(f"sqlite:///{tmp_path / 'memory-legacy.db'}")
	with engine.begin() as connection:
		connection.execute(text("CREATE TABLE structured_memory_items (id VARCHAR(36) PRIMARY KEY, value JSON)"))
		connection.execute(text('INSERT INTO structured_memory_items (id, value) VALUES (:id, :value)'),
			{"id": "legacy", "value": '{"language":"ru"}'})
		_add_memory_provenance(connection)
		_add_memory_provenance(connection)
		connection.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY)"))
		connection.execute(text("CREATE TABLE generation_runs (id VARCHAR(36) PRIMARY KEY)"))
		_create_memory_extraction_runs(connection)
		_create_memory_extraction_runs(connection)
		assert {c["name"] for c in inspect(connection).get_columns("memory_extraction_runs")} == {
			"generation_run_id", "user_id", "status", "created_at", "started_at", "finished_at", "error_code"}
		assert connection.execute(text("SELECT * FROM structured_memory_items")).one() == (
			"legacy", '{"language":"ru"}', None, None, None)
	engine.dispose()


def test_add_user_logins_backfills_unique_values_for_existing_accounts(tmp_path):
	engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
	with engine.begin() as connection:
		connection.execute(text(
			"CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(320) NOT NULL, "
			"password_hash VARCHAR(255) NOT NULL, created_at DATETIME NOT NULL)"
		))
		connection.execute(text(
			"INSERT INTO users (id, email, password_hash, created_at) VALUES "
			"('one', 'poet@example.com', 'hash', '2026-01-01'), "
			"('two', 'poet@other.example', 'hash', '2026-01-02')"
		))
		_add_user_logins(connection)
		_add_user_logins(connection)
		logins = list(connection.scalars(text("SELECT login FROM users ORDER BY created_at")))

	assert logins == ["poet", "poet-2"]
	assert any(
		index["name"] == "ix_users_login" and index["unique"] for index in inspect(engine).get_indexes("users")
	)


def test_add_user_roles_preserves_existing_accounts_and_related_data(tmp_path):
	engine = create_engine(f"sqlite:///{tmp_path / 'legacy-roles.db'}")
	with engine.begin() as connection:
		connection.execute(text(
			"CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(320) NOT NULL, "
			"login VARCHAR(80) NOT NULL, password_hash VARCHAR(255) NOT NULL, created_at DATETIME NOT NULL)"
		))
		connection.execute(text(
			"CREATE TABLE conversations (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL, "
			"title VARCHAR(160) NOT NULL)"
		))
		connection.execute(text(
			"INSERT INTO users (id, email, login, password_hash, created_at) VALUES "
			"('legacy', 'legacy@example.com', 'legacy', 'preserved-hash', '2026-01-01')"
		))
		connection.execute(text(
			"INSERT INTO conversations (id, user_id, title) VALUES ('chat', 'legacy', 'Preserved chat')"
		))
		_add_user_roles(connection)
		_add_user_roles(connection)
		user = connection.execute(text(
			"SELECT email, login, password_hash, role FROM users WHERE id = 'legacy'"
		)).one()
		conversation = connection.execute(text(
			"SELECT user_id, title FROM conversations WHERE id = 'chat'"
		)).one()

	assert user == ("legacy@example.com", "legacy", "preserved-hash", "user")
	assert conversation == ("legacy", "Preserved chat")
	assert any(index["name"] == "uq_users_single_owner" for index in inspect(engine).get_indexes("users"))


def test_create_role_change_audits_is_idempotent(tmp_path):
	engine = create_engine(f"sqlite:///{tmp_path / 'role-audits.db'}")
	with engine.begin() as connection:
		connection.execute(text(
			"CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(320) NOT NULL, "
			"login VARCHAR(80) NOT NULL, password_hash VARCHAR(255) NOT NULL, "
			"role VARCHAR(16) NOT NULL, created_at DATETIME NOT NULL)"
		))
		_create_role_change_audits(connection)
		_create_role_change_audits(connection)

	columns = {column["name"] for column in inspect(engine).get_columns("role_change_audits")}
	assert columns == {
		"id", "actor_user_id", "target_user_id", "old_role", "new_role", "created_at", "correlation_id",
		"diagnostic_correlation_id", "request_id", "instance_id", "diagnostic_schema_version",
	}


def test_create_observability_events_is_idempotent(tmp_path):
	engine = create_engine(f"sqlite:///{tmp_path / 'observability.db'}")
	with engine.begin() as connection:
		connection.execute(text(
			"CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(320) NOT NULL, "
			"login VARCHAR(80) NOT NULL, password_hash VARCHAR(255) NOT NULL, "
			"role VARCHAR(16) NOT NULL, created_at DATETIME NOT NULL)"
		))
		connection.execute(text(
			"CREATE TABLE conversations (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL, "
			"title VARCHAR(160) NOT NULL)"
		))
		_create_observability_events(connection)
		_create_observability_events(connection)

	inspector = inspect(engine)
	assert {column["name"] for column in inspector.get_columns("ai_usage_events")} == {
		"id", "user_id", "conversation_id", "correlation_id", "purpose", "task_type", "provider",
		"model", "prompt_version", "reasoning_effort", "status", "input_tokens", "output_tokens",
		"cached_tokens", "total_tokens", "latency_ms", "estimated_cost_usd", "created_at",
		"diagnostic_correlation_id", "request_id", "generation_run_id",
	}
	assert {column["name"] for column in inspector.get_columns("activity_events")} == {
		"id", "user_id", "event_type", "resource_type", "resource_id", "status", "correlation_id", "created_at",
		"diagnostic_correlation_id", "request_id", "generation_run_id", "diagnostic_schema_version", "diagnostic_envelope", "recorded_at",
	}
	assert {index["name"] for index in inspector.get_indexes("ai_usage_events")} >= {
		"ix_ai_usage_events_user_created", "ix_ai_usage_events_model_created",
		"ix_ai_usage_events_status_created", "ix_ai_usage_events_correlation_id",
	}
	assert {index["name"] for index in inspector.get_indexes("activity_events")} >= {
		"ix_activity_events_user_created", "ix_activity_events_type_created",
		"ix_activity_events_resource", "ix_activity_events_correlation_id",
	}


def test_create_generation_runs_is_idempotent(tmp_path):
	engine = create_engine(f"sqlite:///{tmp_path / 'generation-runs.db'}")
	with engine.begin() as connection:
		connection.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY)"))
		connection.execute(text(
			"CREATE TABLE conversations (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL)"
		))
		connection.execute(text(
			"CREATE TABLE messages (id VARCHAR(36) PRIMARY KEY, conversation_id VARCHAR(36) NOT NULL)"
		))
		_create_generation_runs(connection)
		_create_generation_runs(connection)

	inspector = inspect(engine)
	assert {column["name"] for column in inspector.get_columns("generation_runs")} == {
		"id", "user_id", "conversation_id", "branch_anchor_message_id", "assistant_message_id",
		"idempotency_key", "correlation_id", "provider", "model", "status", "error_code",
		"created_at", "updated_at", "started_at", "finished_at",
		"diagnostic_correlation_id", "origin_request_id", "origin_instance_id",
	}
	assert {index["name"] for index in inspector.get_indexes("generation_runs")} >= {
		"ix_generation_runs_user_status_updated",
		"ix_generation_runs_conversation_status_updated",
		"ix_generation_runs_branch_updated",
		"ix_generation_runs_correlation_id",
		"ix_generation_runs_created_at",
	}
	assert {constraint["name"] for constraint in inspector.get_unique_constraints("generation_runs")} >= {
		"uq_generation_runs_user_idempotency",
		"uq_generation_runs_assistant_message",
	}
	assert {constraint["name"] for constraint in inspector.get_check_constraints("generation_runs")} >= {
		"ck_generation_runs_status",
	}
