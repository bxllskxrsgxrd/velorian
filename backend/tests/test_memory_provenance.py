from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from app.chat.memory import (add_memory_decision, resolve_memory_source,
    upsert_preference_memory, upsert_project_memory)
from app.core.database import SessionLocal
from app.core.models import Conversation, GenerationRun, GenerationRunStatus, Message, StructuredMemoryItem


def make_source(db, user_id, timestamp, conversation_id=None):
    conversation = db.get(Conversation, conversation_id) if conversation_id else Conversation(user_id=user_id, title='Source')
    if not conversation_id:
        db.add(conversation)
        db.flush()
    message = Message(conversation_id=conversation.id, role='user', content='Synthetic source', created_at=timestamp)
    db.add(message)
    db.flush()
    run = GenerationRun(user_id=user_id, conversation_id=conversation.id,
        branch_anchor_message_id=message.id, status=GenerationRunStatus.COMPLETED,
        idempotency_key=str(uuid4()), provider='groq', model='mock', correlation_id=str(uuid4()))
    db.add(run)
    db.flush()
    return resolve_memory_source(db, user_id, run.id)


def test_freshness_reconfirmation_equal_timestamps_and_unproven_writes(authenticated_client):
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as db:
        time = datetime(2026, 1, 1, tzinfo=timezone.utc)
        old, middle, new, equal = [make_source(db, user, time + timedelta(seconds=offset)) for offset in (0, 1, 2, 2)]
        upsert_preference_memory(db, user, 'language', 'Python', source=old)
        upsert_preference_memory(db, user, 'language', 'Python', source=new)
        for source in (old, middle, equal, new, None):
            upsert_preference_memory(db, user, 'LANGUAGE', 'stale', source=source)
        add_memory_decision(db, user, 'Use SQLite', source=old)
    with SessionLocal() as fresh:
        fact = fresh.scalar(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user,
            StructuredMemoryItem.category == 'preferences'))
        assert fact.value == 'Python'
        assert fact.source_message_id == new.message_id
        assert fact.source_generation_run_id == new.generation_run_id
        assert fact.source_created_at.replace(tzinfo=timezone.utc) == new.created_at
        decision = fresh.scalar(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user,
            StructuredMemoryItem.category == 'decisions'))
        assert decision.source_message_id == old.message_id


def test_legacy_upgrade_stale_independent_fact_and_rollback(authenticated_client):
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as db:
        upsert_project_memory(db, user, 'database', 'Legacy')
        old = make_source(db, user, datetime(2026, 1, 1, tzinfo=timezone.utc))
        new = make_source(db, user, datetime(2026, 1, 2, tzinfo=timezone.utc))
        db.commit()
        upsert_project_memory(db, user, 'database', 'Current', source=new)
        upsert_project_memory(db, user, 'database', 'Old', commit=False, source=old)
        upsert_project_memory(db, user, 'independent', 'Allowed', commit=False, source=old)
        db.commit()
        upsert_project_memory(db, user, 'database', 'Rollback', commit=False,
            source=make_source(db, user, datetime(2026, 1, 3, tzinfo=timezone.utc)))
        add_memory_decision(db, user, 'Rollback decision', commit=False, source=old)
        db.rollback()
    with SessionLocal() as fresh:
        rows = list(fresh.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user)))
        assert {row.name: row.value for row in rows} == {'database': 'Current', 'independent': 'Allowed'}
        assert {row.name: row.source_message_id for row in rows} == {'database': new.message_id, 'independent': old.message_id}


def test_source_owner_validation_and_deletion_do_not_remove_memory(authenticated_client):
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as db:
        source = make_source(db, user, datetime(2026, 1, 1, tzinfo=timezone.utc))
        upsert_project_memory(db, user, 'database', 'Current', source=source)
        with pytest.raises(ValueError):
            resolve_memory_source(db, 'wrong-owner', source.generation_run_id)
        with pytest.raises(ValueError):
            upsert_project_memory(db, 'wrong-owner', 'database', 'Wrong', source=source)
        conversation_id = db.get(Message, source.message_id).conversation_id
        db.execute(delete(Message).where(Message.id == source.message_id))
        db.execute(delete(Conversation).where(Conversation.id == conversation_id))
        db.commit()
    with SessionLocal() as fresh:
        fact = fresh.scalar(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user))
        assert fact.value == 'Current' and fact.source_message_id == source.message_id
        with pytest.raises(ValueError):
            resolve_memory_source(fresh, user, source.generation_run_id)
        upsert_project_memory(fresh, user, 'database', 'Unproven')
    with SessionLocal() as fresh:
        assert fresh.scalar(select(StructuredMemoryItem.value).where(StructuredMemoryItem.user_id == user)) == 'Current'


def test_utc_microsecond_order_and_unconfirmed_run(authenticated_client):
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as db:
        early = make_source(db, user, datetime(2026, 1, 1, 12, 0, 0, 1, tzinfo=timezone.utc))
        late = make_source(db, user, datetime(2026, 1, 1, 12, 0, 0, 2, tzinfo=timezone.utc))
        assert late.created_at - early.created_at == timedelta(microseconds=1)
        assert early.created_at.utcoffset() == timedelta(0)
        upsert_project_memory(db, user, 'database', 'Old', source=early)
        upsert_project_memory(db, user, 'database', 'New', source=late)
        db.get(GenerationRun, early.generation_run_id).status = GenerationRunStatus.RUNNING
        db.flush()
        with pytest.raises(ValueError):
            resolve_memory_source(db, user, early.generation_run_id)
        db.rollback()
    with SessionLocal() as fresh:
        fact = fresh.scalar(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user))
        assert fact.value == 'New' and fact.source_message_id == late.message_id
