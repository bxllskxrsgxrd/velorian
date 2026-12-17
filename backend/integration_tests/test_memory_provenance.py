"""PostgreSQL-only Memory checks using the existing isolated service configuration."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
from uuid import uuid4

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

@pytest.fixture(scope='module', autouse=True)
def memory_schema(isolated_services):
    # The suite-wide fixture owns the isolated schema and bucket.
    from app.core.database import Base, engine
    from app.core import models  # noqa: F401
    assert engine.dialect.name == 'postgresql'
    Base.metadata.create_all(engine)
    from app.core.migrations import run_migrations
    with engine.begin() as connection:
        run_migrations(connection)


def test_pg_legacy_memory_migration():
    from app.core.database import engine
    from app.core.migrations import _add_memory_provenance, _create_memory_extraction_runs
    schema = 'memory_migration_' + uuid4().hex
    with engine.connect() as connection, connection.begin():
        connection.execute(text(f'CREATE SCHEMA {schema}'))
        try:
            connection.execute(text(f'SET LOCAL search_path TO {schema}'))
            connection.execute(text('CREATE TABLE structured_memory_items (id VARCHAR(36) PRIMARY KEY, value JSON)'))
            connection.execute(text('INSERT INTO structured_memory_items VALUES (:id, :value)'),
                {'id': 'legacy', 'value': '{"language":"ru"}'})
            _add_memory_provenance(connection)
            _add_memory_provenance(connection)
            connection.execute(text('CREATE TABLE users (id VARCHAR(36) PRIMARY KEY)'))
            connection.execute(text('CREATE TABLE generation_runs (id VARCHAR(36) PRIMARY KEY)'))
            _create_memory_extraction_runs(connection)
            _create_memory_extraction_runs(connection)
            row = connection.execute(text('SELECT * FROM structured_memory_items')).one()
            assert tuple(row) == ('legacy', {'language': 'ru'}, None, None, None)
        finally:
            connection.execute(text(f'DROP SCHEMA {schema} CASCADE'))


@pytest.mark.parametrize('starting_schema', ['new', 'before_provenance', 'after_provenance'])
def test_pg_cumulative_memory_migrations_preserve_populated_schema(starting_schema):
    from app.core.database import Base, engine
    from app.core.migrations import MIGRATIONS, run_migrations
    from app.core.models import StructuredMemoryItem
    schema = 'memory_acceptance_' + uuid4().hex
    ids = {name: str(uuid4()) for name in ('user', 'conversation', 'message', 'run', 'memory', 'usage')}
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA {schema}'))
    try:
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO {schema}'))
            Base.metadata.create_all(connection)
            run_migrations(connection)
            if starting_schema != 'new':
                connection.execute(text('DROP TABLE memory_extraction_runs'))
                connection.execute(text("DELETE FROM schema_migrations WHERE version = '20261217_02_memory_extraction_runs'"))
            if starting_schema == 'before_provenance':
                for column in ('source_message_id', 'source_generation_run_id', 'source_created_at'):
                    connection.execute(text(f'ALTER TABLE structured_memory_items DROP COLUMN {column}'))
                connection.execute(text("DELETE FROM schema_migrations WHERE version = '20261217_01_memory_provenance'"))
            connection.execute(text("INSERT INTO users (id, email, login, password_hash, role, created_at) "
                "VALUES (:id, 'synthetic@example.test', 'synthetic', 'test-only', 'user', CURRENT_TIMESTAMP)"), {'id': ids['user']})
            connection.execute(text("INSERT INTO conversations (id, user_id, title, created_at, updated_at) "
                "VALUES (:id, :user_id, 'Synthetic', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
                {'id': ids['conversation'], 'user_id': ids['user']})
            connection.execute(text("INSERT INTO messages (id, conversation_id, role, content, status, search_mode, is_active, created_at) "
                "VALUES (:id, :conversation_id, 'user', 'Synthetic', 'done', 'none', TRUE, CURRENT_TIMESTAMP)"),
                {'id': ids['message'], 'conversation_id': ids['conversation']})
            connection.execute(text("INSERT INTO generation_runs (id, user_id, conversation_id, branch_anchor_message_id, "
                "idempotency_key, status, created_at, updated_at) VALUES (:id, :user_id, :conversation_id, "
                ":message_id, 'synthetic-key', 'completed', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
                {'id': ids['run'], 'user_id': ids['user'], 'conversation_id': ids['conversation'], 'message_id': ids['message']})
            connection.execute(text("INSERT INTO structured_memory_items (id, user_id, category, name, value, created_at, updated_at) "
                "VALUES (:id, :user_id, 'preferences', 'language', CAST(:value AS JSON), CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
                {'id': ids['memory'], 'user_id': ids['user'], 'value': '"ru"'})
            connection.execute(text("INSERT INTO ai_usage_events (id, user_id, conversation_id, purpose, task_type, provider, "
                "model, prompt_version, status, latency_ms, created_at) VALUES (:id, :user_id, :conversation_id, "
                "'chat', 'generation', 'groq', 'mock', 'test', 'success', 1, CURRENT_TIMESTAMP)"),
                {'id': ids['usage'], 'user_id': ids['user'], 'conversation_id': ids['conversation']})
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO {schema}'))
            run_migrations(connection)
            run_migrations(connection)
            assert len(connection.execute(text('SELECT version FROM schema_migrations')).all()) == len(MIGRATIONS)
            assert not connection.execute(text('SELECT generation_run_id FROM memory_extraction_runs')).first()
            for table, key in (('users', 'user'), ('conversations', 'conversation'), ('messages', 'message'),
                               ('generation_runs', 'run'), ('structured_memory_items', 'memory'), ('ai_usage_events', 'usage')):
                assert connection.scalar(text(f'SELECT id FROM {table} WHERE id = :id'), {'id': ids[key]}) == ids[key]
            with Session(bind=connection) as session:
                item = session.get(StructuredMemoryItem, ids['memory'])
                assert item is not None
                assert item.source_message_id is None and item.source_generation_run_id is None and item.source_created_at is None
            inspector = inspect(connection)
            assert inspector.get_pk_constraint('memory_extraction_runs')['constrained_columns'] == ['generation_run_id']
            assert {fk['referred_table'] for fk in inspector.get_foreign_keys('memory_extraction_runs')} == {'users', 'generation_runs'}
            assert 'ix_memory_extraction_runs_user_id' in {index['name'] for index in inspector.get_indexes('memory_extraction_runs')}
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA {schema} CASCADE'))


@pytest.mark.parametrize('existing', [False, True])
def test_pg_concurrent_upsert_keeps_newest_source(existing):
    from app.core.database import SessionLocal
    from app.core.models import User, Conversation, Message, GenerationRun, GenerationRunStatus, StructuredMemoryItem
    from app.chat.memory import resolve_memory_source, upsert_preference_memory
    with SessionLocal() as db:
        identity = uuid4().hex
        user = User(email=identity + '@example.com', login=identity, password_hash='test-only')
        db.add(user)
        db.flush()
        user_id = user.id
        conversation = Conversation(user_id=user_id, title='Provenance')
        db.add(conversation)
        db.flush()
        sources = []
        for offset in (0, 1):
            message = Message(conversation_id=conversation.id, role='user', content='Synthetic',
                created_at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=offset))
            db.add(message)
            db.flush()
            run = GenerationRun(user_id=user_id, conversation_id=conversation.id,
                branch_anchor_message_id=message.id, status=GenerationRunStatus.COMPLETED,
                idempotency_key=uuid4().hex, provider='groq', model='mock')
            db.add(run)
            db.flush()
            sources.append(resolve_memory_source(db, user_id, run.id))
        db.commit()
        if existing:
            upsert_preference_memory(db, user_id, 'language', 'legacy')
    barrier = threading.Barrier(2)
    def persist(source, value):
        with SessionLocal() as db:
            barrier.wait(timeout=5)
            upsert_preference_memory(db, user_id, 'language', value, source=source)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(persist, source, value) for source, value in zip(sources, ('old', 'new'))]
        for future in futures:
            future.result(timeout=10)
    with SessionLocal() as db:
        rows = list(db.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user_id)))
        assert len(rows) == 1
        assert rows[0].value == 'new' and rows[0].source_message_id == sources[1].message_id


def test_pg_atomic_memory_claim():
    from app.core.database import SessionLocal
    from app.core.models import User, Conversation, Message, GenerationRun, GenerationRunStatus, MemoryExtractionRun
    from app.chat.memory_extractions import claim_memory_extraction
    with SessionLocal() as db:
        identity = uuid4().hex
        user = User(email=identity + '@example.com', login=identity, password_hash='synthetic')
        db.add(user)
        db.flush()
        user_id = user.id
        conversation = Conversation(user_id=user_id, title='Claim')
        db.add(conversation)
        db.flush()
        message = Message(conversation_id=conversation.id, role='user', content='Synthetic')
        db.add(message)
        db.flush()
        run = GenerationRun(user_id=user_id, conversation_id=conversation.id,
            branch_anchor_message_id=message.id, status=GenerationRunStatus.COMPLETED,
            idempotency_key=uuid4().hex, provider='groq', model='mock')
        db.add(run)
        db.commit()
        run_id = run.id
    barrier = threading.Barrier(2)
    def claim():
        with SessionLocal() as db:
            barrier.wait(timeout=5)
            return claim_memory_extraction(db, user_id, run_id)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim) for _ in range(2)]
        assert sorted(f.result(timeout=10) for f in futures) == [False, True]
    with SessionLocal() as db:
        assert db.get(MemoryExtractionRun, run_id).status == 'processing'
