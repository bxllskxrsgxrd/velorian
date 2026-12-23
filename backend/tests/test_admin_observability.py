"""Read-only admin readers, using synthetic SQL and bounded diagnostic files."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from app.auth.roles import UserRole
from app.core.database import SessionLocal
from app.core.event_contracts import build_event, serialize_event
from app.core.models import AIUsageEvent, GenerationRun, GenerationRunStatus, RoleChangeAudit, SecurityAuditEvent, User
from app.core.security_audit import make_event, require_event
from test_independent_generations import _seed_generation
from test_profile import _create_identity, _set_session, _usage_event

PATHS = ['/api/admin/generation-runs', '/api/admin/agent-activity', '/api/admin/security']


@pytest.fixture
def seeded_receipts():
    ids = []
    yield ids
    with SessionLocal() as db:
        db.execute(delete(AIUsageEvent).where(AIUsageEvent.id.in_(ids)))
        db.commit()


@pytest.mark.parametrize('role', [None, UserRole.USER, UserRole.ADMIN, UserRole.OWNER])
def test_readers_enforce_live_roles(client, role):
    if role:
        uid, _ = _create_identity('reader-role', role)
        _set_session(client, uid)
    for path in PATHS:
        assert client.get(path).status_code == (401 if role is None else 403 if role == UserRole.USER else 200)
    if role in {UserRole.ADMIN, UserRole.OWNER}:
        with SessionLocal() as db:
            db.get(User, uid).role = UserRole.USER
            db.commit()
        for path in PATHS:
            assert client.get(path).status_code == 403


def test_generations_paginate_and_aggregate_only_direct_owned_receipts(authenticated_client, seeded_receipts):
    client = authenticated_client
    ids = _seed_generation(client)
    other, _ = _create_identity('reader-other')
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    with SessionLocal() as db:
        db.get(User, ids['user_id']).role = UserRole.ADMIN
        run = db.get(GenerationRun, ids['run_id'])
        run.started_at, run.finished_at = now, now + timedelta(seconds=2)
        run.status, run.provider, run.model = GenerationRunStatus.COMPLETED, 'groq', 'gpt-oss-120b'
        run.error_code = 'private exception /srv/private'
        for uid, cost, tokens in [(ids['user_id'], Decimal('0.01'), 4), (ids['user_id'], None, None), (other, Decimal('99'), 99)]:
            receipt = _usage_event(user_id=uid, conversation_id=None, purpose='chat', provider='groq', model='gpt-oss-120b',
                status='success', created_at=now, input_tokens=tokens, output_tokens=tokens, cached_tokens=None, cost=cost)
            receipt.generation_run_id = run.id
            seeded_receipts.append(receipt.id)
            db.add(receipt)
        db.commit()
        before = tuple(db.execute(select(GenerationRun.__table__).where(GenerationRun.id == run.id)).one())
    params = {'runId': ids['run_id'], 'period': 'all', 'pageSize': 1}
    response = client.get(PATHS[0], params=params)
    assert response.status_code == 200
    data = response.json()
    assert data['total'] == data['totalPages'] == 1
    item, = data['runs']
    # UTC timestamps are not a persisted monotonic duration (LOG.3.2 contract).
    assert item['id'] == ids['run_id'] and item['durationMs'] is None
    assert item['user']['id'] == ids['user_id'] and item['errorCode'] is None
    assert item['usage'] == dict(requestCount=2, inputTokens=4, outputTokens=4, totalTokens=8, cachedTokens=None,
        knownCostUsd='0.01000000', unknownCostCount=1, unknownTokenCount=1)
    for key, value in [('status', 'failed'), ('provider', 'gemini'), ('model', 'absent'), ('userId', other)]:
        assert client.get(PATHS[0], params=dict(params, **{key: value})).json()['runs'] == []
    assert client.get(PATHS[0], params=dict(params, page=2)).json()['runs'] == []
    for secret in ['password_hash', 'idempotency', 'private exception', '/srv/', 'correlation_id', 'content']:
        assert secret not in response.text
    assert response.headers['cache-control'] == 'no-store'
    with SessionLocal() as db:
        assert tuple(db.execute(select(GenerationRun.__table__).where(GenerationRun.id == ids['run_id'])).one()) == before


def test_agent_window_filters_cursor_changes_and_no_raw_data(client, monkeypatch, tmp_path):
    from app.admin import observability as reader
    uid, _ = _create_identity('reader-agent', UserRole.ADMIN)
    _set_session(client, uid)
    path = tmp_path / 'events.jsonl'
    monkeypatch.setattr(reader, 'settings', replace(reader.settings, observability_log_path=path, observability_log_backup_count=0))
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    events = [build_event(kind, level='INFO', status='success', user_id=uid, created_at=now + timedelta(seconds=i))
              for i, kind in enumerate(['CONTEXT_BUILD_FINISHED', 'MEMORY_RETRIEVAL_FINISHED', 'RAG_RETRIEVAL_FINISHED'])]
    user_event = build_event('auth.login', level='INFO', status='success', user_id=uid)
    def write(items):
        path.write_text(''.join(serialize_event(event) + '\n' for event in items) + '{"raw":"PRIVATE_TEXT"}\n')
    write([*events, user_event])
    first = client.get(PATHS[1], params={'pageSize': 1}).json()
    assert first['events'][0]['event_type'] == 'RAG_RETRIEVAL_FINISHED'
    assert first['completeness'] == 'partial' and first['source']['legacy_records'] == 1
    second = client.get(PATHS[1], params={'pageSize': 1, 'cursor': first['next_cursor']})
    assert second.json()['events'][0]['event_type'] == 'MEMORY_RETRIEVAL_FINISHED'
    assert client.get(PATHS[1], params={'eventType': 'CONTEXT_BUILD_FINISHED', 'userId': uid}).json()['events'][0]['event_id'] == events[0].event_id
    assert client.get(PATHS[1], params={'status': 'error'}).json()['events'] == []
    assert client.get(PATHS[1], params={'eventType': 'auth.login'}).status_code == 422
    write(events[:1])
    assert client.get(PATHS[1], params={'cursor': first['next_cursor']}).status_code == 409
    assert client.get(PATHS[1], params={'cursor': 'bad'}).status_code == 422
    assert 'PRIVATE_TEXT' not in second.text and str(path) not in second.text


def test_security_reads_both_canonical_stores_without_activity_duplicates(client):
    uid, _ = _create_identity('reader-security', UserRole.ADMIN)
    target, _ = _create_identity('reader-subject')
    _set_session(client, uid)
    event = make_event('security.authentication', status='success', actor_type='user', actor_user_id=uid, subject_user_id=target)
    audit_id = str(uuid4())
    with SessionLocal() as db:
        require_event(db, event)
        db.add(RoleChangeAudit(id=audit_id, actor_user_id=uid, target_user_id=target, old_role=UserRole.USER,
            new_role=UserRole.ADMIN, created_at=event.created_at + timedelta(seconds=1), correlation_id='PRIVATE_LEGACY'))
        db.commit()
    params = {'actorUserId': uid, 'subjectUserId': target, 'period': 'all', 'pageSize': 1}
    first = client.get(PATHS[2], params=params)
    assert first.status_code == 200 and first.json()['total'] == 2
    assert first.json()['events'][0]['id'] == audit_id
    assert first.json()['events'][0]['source'] == 'role_change_audit'
    assert first.json()['events'][0]['oldRole'] == 'user'
    second = client.get(PATHS[2], params=dict(params, page=2))
    assert second.json()['events'][0]['id'] == event.event_id
    assert client.get(PATHS[2], params=dict(params, eventType='security.authentication')).json()['total'] == 1
    for text in ['PRIVATE_LEGACY', 'envelope', 'password', 'metadata', 'request_id']:
        assert text not in first.text + second.text


@pytest.mark.parametrize('path', PATHS)
@pytest.mark.parametrize('params', [{'pageSize': 101}, {'period': 'bad'}, {'pageSize': 0}])
def test_reader_bounds(client, path, params):
    uid, _ = _create_identity('reader-bounds', UserRole.ADMIN)
    _set_session(client, uid)
    assert client.get(path, params=params).status_code == 422
