"""P.1 migration checks against the isolated local PostgreSQL service only."""

from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import Base
from app.core.migrations import _add_projects_and_memory_scopes
from app.chat.memory import upsert_preference_memory


@pytest.fixture
def pg_engine():
	schema = "velorian_p1_" + uuid4().hex
	credentials = dict(host="127.0.0.1", port=55439, dbname="velorian_integration",
		user="velorian_test", password="velorian_test_only", connect_timeout=5)
	with psycopg.connect(**credentials) as connection:
		connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
	url = URL.create("postgresql+psycopg", username=credentials["user"], password=credentials["password"],
		host=credentials["host"], port=credentials["port"], database=credentials["dbname"],
		query={"options": f"-csearch_path={schema}"})
	engine = create_engine(url)
	try:
		yield engine
	finally:
		engine.dispose()
		with psycopg.connect(**credentials) as connection:
			connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_pg_migrates_legacy_memory_and_preserves_scoped_uniqueness(pg_engine):
	with pg_engine.begin() as connection:
		Base.metadata.create_all(connection)
		connection.execute(text("ALTER TABLE conversations DROP CONSTRAINT fk_conversations_owner_project"))
		connection.execute(text("ALTER TABLE conversations DROP COLUMN project_id"))
		connection.execute(text("ALTER TABLE structured_memory_items DROP CONSTRAINT fk_structured_memory_owner_project"))
		connection.execute(text("ALTER TABLE structured_memory_items DROP CONSTRAINT ck_structured_memory_scope_project"))
		connection.execute(text("ALTER TABLE structured_memory_items DROP CONSTRAINT ck_structured_memory_scope"))
		connection.execute(text("ALTER TABLE structured_memory_items DROP COLUMN project_id"))
		connection.execute(text("ALTER TABLE structured_memory_items DROP COLUMN scope"))
		connection.execute(text("ALTER TABLE structured_memory_items ADD CONSTRAINT uq_structured_memory_user_category_name UNIQUE(user_id,category,name)"))
		connection.execute(text("DROP TABLE projects"))
		connection.execute(text("INSERT INTO users (id,email,login,password_hash,role,created_at) VALUES ('user','p1@example.test','p1','test','user',CURRENT_TIMESTAMP)"))
		connection.execute(text("INSERT INTO conversations (id,user_id,title,created_at,updated_at) VALUES ('chat','user','Legacy',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
		connection.execute(text("INSERT INTO structured_memory_items (id,user_id,category,name,value,source_message_id,source_generation_run_id,source_created_at,created_at,updated_at) VALUES ('memory','user','preferences','language',CAST(:value AS JSON),'message','run',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"), {"value": '"ru"'})
	with pg_engine.begin() as connection:
		_add_projects_and_memory_scopes(connection)
		_add_projects_and_memory_scopes(connection)
		assert connection.execute(text("SELECT id,project_id FROM conversations")).one() == ("chat", None)
		assert connection.execute(text("SELECT scope,project_id,source_message_id,source_generation_run_id FROM structured_memory_items WHERE id='memory'")).one() == ("unassigned", None, "message", "run")
		connection.execute(text("INSERT INTO projects (id,user_id,name,created_at,updated_at) VALUES ('project','user','Test',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
		connection.execute(text("INSERT INTO structured_memory_items (id,user_id,scope,project_id,category,name,value,created_at,updated_at) VALUES ('project-memory','user','project','project','preferences','language',CAST(:value AS JSON),CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"), {"value": '"en"'})
	with Session(pg_engine) as db:
		fact = upsert_preference_memory(db, "user", "language", "updated")
		assert fact.id == "memory" and fact.scope == "unassigned"
	with pg_engine.connect() as connection:
		assert connection.scalar(text("SELECT COUNT(*) FROM structured_memory_items WHERE name='language'")) == 2
	with pytest.raises(IntegrityError), pg_engine.begin() as connection:
		connection.execute(text("INSERT INTO structured_memory_items (id,user_id,scope,project_id,category,name,value,created_at,updated_at) VALUES ('duplicate','user','project','project','preferences','language',CAST(:value AS JSON),CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"), {"value": '"bad"'})
	with pg_engine.begin() as connection:
		connection.execute(text("INSERT INTO users (id,email,login,password_hash,role,created_at) VALUES ('other','other@example.test','other','test','user',CURRENT_TIMESTAMP)"))
	with pytest.raises(IntegrityError), pg_engine.begin() as connection:
		connection.execute(text("INSERT INTO conversations (id,user_id,project_id,title,created_at,updated_at) VALUES ('foreign-chat','other','project','Invalid',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
	with pytest.raises(IntegrityError), pg_engine.begin() as connection:
		connection.execute(text("INSERT INTO structured_memory_items (id,user_id,scope,project_id,category,name,value,created_at,updated_at) VALUES ('foreign-memory','other','project','project','preferences','language',CAST(:value AS JSON),CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"), {"value": '"bad"'})
