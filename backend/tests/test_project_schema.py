"""P.1 schema contracts on isolated SQLite databases."""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import Base
from app.core.models import Conversation, Project, StructuredMemoryItem, User
from app.chat.memory import read_user_memory, retrieve_relevant_memory, upsert_preference_memory
from app.core.migrations import _add_projects_and_memory_scopes


@pytest.fixture
def engine(tmp_path):
	engine = create_engine(f"sqlite:///{tmp_path / 'projects.db'}")
	@event.listens_for(engine, "connect")
	def enable_foreign_keys(dbapi_connection, _record):
		dbapi_connection.execute("PRAGMA foreign_keys=ON")
	Base.metadata.create_all(engine)
	yield engine
	engine.dispose()


def test_project_ownership_and_memory_scope_constraints(engine):
	with Session(engine) as db:
		first, second = [User(email=f"{key}@example.test", login=key, password_hash="test") for key in ("first", "second")]
		db.add_all((first, second))
		db.flush()
		one, two = Project(user_id=first.id, name="Same name"), Project(user_id=first.id, name="Same name")
		other = Project(user_id=second.id, name="Other")
		db.add_all((one, two, other))
		db.commit()
		ids = first.id, second.id, one.id, two.id

	first_id, second_id, one_id, two_id = ids
	with engine.begin() as connection:
		connection.execute(text("INSERT INTO conversations (id, user_id, title, created_at, updated_at) VALUES (:id, :user, 'Plain', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": str(uuid4()), "user": first_id})
		connection.execute(text("INSERT INTO conversations (id, user_id, project_id, title, created_at, updated_at) VALUES (:id, :user, :project, 'Scoped', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": str(uuid4()), "user": first_id, "project": one_id})
		for scope, project_id in (("global", None), ("unassigned", None), ("project", one_id), ("project", two_id)):
			connection.execute(text("INSERT INTO structured_memory_items (id, user_id, scope, project_id, category, name, value, created_at, updated_at) VALUES (:id, :user, :scope, :project, 'preferences', 'language', :value, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": str(uuid4()), "user": first_id, "scope": scope, "project": project_id, "value": '"ru"'})
		for value in ('"one"', '"two"'):
			connection.execute(text("INSERT INTO structured_memory_items (id, user_id, scope, category, value, created_at, updated_at) VALUES (:id, :user, 'unassigned', 'decisions', :value, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": str(uuid4()), "user": first_id, "value": value})

	invalid_memory = (("global", one_id, first_id), ("unassigned", one_id, first_id),
		("project", None, first_id), ("invalid", None, first_id), (None, None, first_id),
		("project", one_id, second_id))
	for scope, project_id, user_id in invalid_memory:
		with pytest.raises(IntegrityError), engine.begin() as connection:
			connection.execute(text("INSERT INTO structured_memory_items (id, user_id, scope, project_id, category, name, value, created_at, updated_at) VALUES (:id, :user, :scope, :project, 'preferences', 'language', :value, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": str(uuid4()), "user": user_id, "scope": scope, "project": project_id, "value": '"bad"'})
	for user_id, project_id in ((second_id, one_id),):
		with pytest.raises(IntegrityError), engine.begin() as connection:
			connection.execute(text("INSERT INTO conversations (id, user_id, project_id, title, created_at, updated_at) VALUES (:id, :user, :project, 'Invalid', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": str(uuid4()), "user": user_id, "project": project_id})
	for scope, project_id in (("global", None), ("unassigned", None), ("project", one_id)):
		with pytest.raises(IntegrityError), engine.begin() as connection:
			connection.execute(text("INSERT INTO structured_memory_items (id, user_id, scope, project_id, category, name, value, created_at, updated_at) VALUES (:id, :user, :scope, :project, 'preferences', 'language', :value, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"), {"id": str(uuid4()), "user": first_id, "scope": scope, "project": project_id, "value": '"duplicate"'})

	with Session(engine) as db:
		item = upsert_preference_memory(db, first_id, "language", "updated")
		assert item.scope == "unassigned" and item.value == "updated"
		assert db.query(StructuredMemoryItem).filter_by(user_id=first_id, name="language").count() == 4
		assert {fact.value for fact in db.query(StructuredMemoryItem).filter_by(user_id=first_id, name="language") if fact.scope != "unassigned"} == {"ru"}
		assert read_user_memory(db, first_id)["preferences"] == {"language": "updated"}
		assert all(fact.scope == "unassigned" for fact in retrieve_relevant_memory(db, first_id, "language"))
	with pytest.raises(IntegrityError), engine.begin() as connection:
		connection.execute(text("DELETE FROM projects WHERE id=:id"), {"id": one_id})
	with engine.begin() as connection:
		connection.execute(text("DELETE FROM users WHERE id=:id"), {"id": first_id})
		assert connection.scalar(text("SELECT COUNT(*) FROM projects WHERE user_id=:id"), {"id": first_id}) == 0
		assert connection.scalar(text("SELECT COUNT(*) FROM conversations WHERE user_id=:id"), {"id": first_id}) == 0
		assert connection.scalar(text("SELECT COUNT(*) FROM structured_memory_items WHERE user_id=:id"), {"id": first_id}) == 0


def test_sqlite_migration_preserves_legacy_rows_and_children(tmp_path):
	engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
	@event.listens_for(engine, "connect")
	def enable_foreign_keys(dbapi_connection, _record):
		dbapi_connection.execute("PRAGMA foreign_keys=ON")
	with engine.begin() as connection:
		connection.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY)"))
		connection.execute(text("CREATE TABLE conversations (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE, title VARCHAR(160) NOT NULL, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, deleted_at DATETIME)"))
		connection.execute(text("CREATE TABLE messages (id VARCHAR(36) PRIMARY KEY, conversation_id VARCHAR(36) REFERENCES conversations(id) ON DELETE CASCADE)"))
		connection.execute(text("CREATE TABLE attachments (id VARCHAR(36) PRIMARY KEY, conversation_id VARCHAR(36) REFERENCES conversations(id) ON DELETE CASCADE, message_id VARCHAR(36) REFERENCES messages(id) ON DELETE CASCADE)"))
		connection.execute(text("CREATE TABLE document_chunks (id INTEGER PRIMARY KEY, conversation_id VARCHAR(36) REFERENCES conversations(id) ON DELETE CASCADE, attachment_id VARCHAR(36) REFERENCES attachments(id) ON DELETE CASCADE)"))
		connection.execute(text("CREATE TABLE generation_runs (id VARCHAR(36) PRIMARY KEY, conversation_id VARCHAR(36) REFERENCES conversations(id) ON DELETE CASCADE, branch_anchor_message_id VARCHAR(36) REFERENCES messages(id) ON DELETE CASCADE)"))
		connection.execute(text("CREATE TABLE memory_extraction_runs (generation_run_id VARCHAR(36) PRIMARY KEY REFERENCES generation_runs(id) ON DELETE CASCADE)"))
		connection.execute(text("CREATE TABLE branch_summaries (id VARCHAR(36) PRIMARY KEY, conversation_id VARCHAR(36) REFERENCES conversations(id) ON DELETE CASCADE)"))
		connection.execute(text("CREATE TABLE ai_usage_events (id VARCHAR(36) PRIMARY KEY, conversation_id VARCHAR(36) REFERENCES conversations(id) ON DELETE SET NULL)"))
		connection.execute(text("CREATE TABLE structured_memory_items (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE, category VARCHAR(16) NOT NULL, name VARCHAR(160), value JSON NOT NULL, source_message_id VARCHAR(36), source_generation_run_id VARCHAR(36), source_created_at DATETIME, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, CONSTRAINT uq_structured_memory_user_category_name UNIQUE(user_id, category, name))"))
		connection.execute(text("INSERT INTO users VALUES ('user')"))
		connection.execute(text("INSERT INTO conversations (id,user_id,title,created_at,updated_at) VALUES ('chat','user','Legacy',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
		connection.execute(text("INSERT INTO messages VALUES ('message','chat')"))
		connection.execute(text("INSERT INTO attachments VALUES ('attachment','chat','message')"))
		connection.execute(text("INSERT INTO document_chunks VALUES (1,'chat','attachment')"))
		connection.execute(text("INSERT INTO generation_runs VALUES ('run','chat','message')"))
		connection.execute(text("INSERT INTO memory_extraction_runs VALUES ('run')"))
		connection.execute(text("INSERT INTO branch_summaries VALUES ('summary','chat')"))
		connection.execute(text("INSERT INTO ai_usage_events VALUES ('usage','chat')"))
		connection.execute(text("INSERT INTO structured_memory_items VALUES ('memory','user','preferences','language','\"ru\"','message','run','2026-01-01',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
		connection.execute(text("INSERT INTO structured_memory_items VALUES ('project-fact','user','project','repository','\"legacy\"',NULL,NULL,NULL,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
		connection.execute(text("INSERT INTO structured_memory_items VALUES ('decision','user','decisions',NULL,'\"keep\"',NULL,NULL,NULL,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
	with engine.connect() as connection:
		connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
		connection.commit()
		with connection.begin():
			_add_projects_and_memory_scopes(connection)
			_add_projects_and_memory_scopes(connection)
			assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
		connection.exec_driver_sql("PRAGMA foreign_keys=ON")
		connection.commit()
		assert connection.scalar(text("PRAGMA foreign_keys")) == 1
		assert connection.execute(text("SELECT id,project_id FROM conversations")).one() == ("chat", None)
		assert connection.execute(text("SELECT id,scope,project_id,value,source_message_id,source_generation_run_id,source_created_at FROM structured_memory_items WHERE id='memory'")).one() == ("memory", "unassigned", None, '"ru"', "message", "run", "2026-01-01")
		assert connection.execute(text("SELECT id,scope,project_id FROM structured_memory_items WHERE id IN ('project-fact','decision') ORDER BY id")).all() == [("decision", "unassigned", None), ("project-fact", "unassigned", None)]
		assert connection.scalar(text("SELECT id FROM messages")) == "message"
		for table, column, expected in (("attachments", "id", "attachment"),
			("document_chunks", "id", 1), ("generation_runs", "id", "run"),
			("memory_extraction_runs", "generation_run_id", "run"),
			("branch_summaries", "id", "summary"), ("ai_usage_events", "id", "usage")):
			assert connection.scalar(text(f"SELECT {column} FROM {table}")) == expected
	engine.dispose()
