"""PostgreSQL-only Memory checks using the existing isolated service configuration."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import shutil
import threading
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest
from sqlalchemy import select, text

from conftest import PG, SCHEMA, TEST_DIR


@pytest.fixture(scope='session', autouse=True)
def isolated_services():
    # Override the shared PostgreSQL/S3 fixture: these tests need no storage bucket.
    from app.core.database import Base, engine
    from app.core import models  # noqa: F401
    with psycopg.connect(**PG) as connection:
        connection.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(SCHEMA)))
    try:
        assert engine.dialect.name == 'postgresql'
        Base.metadata.create_all(engine)
        from app.core.migrations import run_migrations
        with engine.begin() as connection:
            run_migrations(connection)
        yield
    finally:
        engine.dispose()
        with psycopg.connect(**PG) as connection:
            connection.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(SCHEMA)))
        shutil.rmtree(TEST_DIR, ignore_errors=True)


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
