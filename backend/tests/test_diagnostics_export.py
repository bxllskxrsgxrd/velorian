"""Synthetic owner-only downloads, privacy boundary and mandatory audit."""
import json
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from app.core.database import SessionLocal
from app.core.models import AIUsageEvent, SecurityAuditEvent, User
from app.core import security_audit
from test_generation_timeline import timeline
from test_profile import _create_identity, _set_session, _usage_event

KIND = 'security.diagnostics_export_prepared'


@pytest.fixture
def export_case(timeline):
    client, ids, event, write, path, _ = timeline
    with SessionLocal() as db:
        db.get(User, ids['user_id']).role = 'owner'
        db.commit()
    yield client, ids, event, write, path, f"/api/admin/generation-runs/{ids['run_id']}/diagnostics/export"
    with SessionLocal() as db:
        db.execute(delete(AIUsageEvent).where(AIUsageEvent.generation_run_id == ids['run_id']))
        db.get(User, ids['user_id']).role = 'user'
        db.commit()


@pytest.mark.parametrize('role', [None, 'user', 'admin'])
def test_export_rejects_nonowners(client, role):
    if role:
        from app.auth.roles import UserRole
        uid, _ = _create_identity('export-denied', UserRole(role))
        _set_session(client, uid)
    result = client.post(f'/api/admin/generation-runs/{uuid4()}/diagnostics/export')
    assert result.status_code == (401 if role is None else 403)
    assert 'attachment' not in result.headers.get('content-disposition', '')


def test_export_preserves_links_measurements_nulls_and_committed_audit(export_case):
    client, ids, event, write, _, url = export_case
    root = event('CONTEXT_BUILD_FINISHED', metadata={'estimated_input_tokens': 100})
    first = event('AI_FIRST_CONTENT', parent_event_id=root.event_id, sequence=0, metadata={'ttft_ms': 4, 'attempt': 'full'})
    finish = event('AI_PROVIDER_ATTEMPT_FINISHED', parent_event_id=first.event_id, usage_event_id=str(uuid4()),
        metadata={'attempt': 'compact', 'finish_reason': 'stop', 'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12, 'cached_tokens': None})
    write(finish, first, root)
    with SessionLocal() as db:
        receipt = _usage_event(id=finish.usage_event_id, user_id=ids['user_id'], conversation_id=ids['conversation_id'], purpose='chat',
            provider='groq', model='gpt-oss-120b', status='success', created_at=finish.created_at, input_tokens=10, output_tokens=2,
            cached_tokens=None, cost=Decimal('0.00010000'))
        receipt.generation_run_id = ids['run_id']
        db.add(receipt)
        db.commit()
    response = client.post(url)
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('application/json')
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['content-disposition'] == 'attachment; filename="velorian-diagnostics.json"'
    assert len(response.content) <= 512 * 1024
    data = response.json()
    assert data['export_schema_version'] == 1 and 'version' in data['application']
    assert data['completeness']['state'] in {'unknown', 'partial'}
    assert data['completeness']['confirmed_event_loss'] is None
    exported = {item['event']['event_type']: item['event'] for item in data['entries']}
    assert exported['AI_FIRST_CONTENT']['parent_event_id'] == exported['CONTEXT_BUILD_FINISHED']['event_id']
    assert exported['AI_FIRST_CONTENT']['generation_run_id'] == data['run']['id']
    assert exported['AI_FIRST_CONTENT']['metrics']['ttft_ms'] == 4
    assert exported['CONTEXT_BUILD_FINISHED']['estimated_tokens']['input_tokens'] == 100
    assert exported['AI_PROVIDER_ATTEMPT_FINISHED']['provider_usage']['input_tokens'] == 10
    assert exported['AI_PROVIDER_ATTEMPT_FINISHED']['provider_usage']['cached_tokens'] is None
    assert data['receipts'][0]['estimated_cost_usd'] == '0.00010000'
    assert data['receipts'][0]['cached_tokens'] is None
    for raw in [*ids.values(), root.event_id, first.event_id, finish.event_id, finish.usage_event_id, root.correlation_id,
                root.request_id, root.instance_id, root.created_at.isoformat(), 'PRIVATE_UNREGISTERED_MODEL']:
        if raw: assert raw not in response.text
    assert 'next_cursor' not in data and 'view_id' not in data
    with SessionLocal() as db:
        audit = db.scalar(select(SecurityAuditEvent).where(SecurityAuditEvent.event_type == KIND,
            SecurityAuditEvent.actor_user_id == ids['user_id']))
        assert audit is not None
        envelope = json.loads(audit.envelope)
        assert envelope['generation_run_id'] == ids['run_id']
        assert envelope['metadata'] == {'source': 'http', 'result': 'prepared', 'resource_type': 'generation_run', 'export_bytes': len(response.content)}
        assert envelope['correlation_id'] and envelope['request_id']
        assert 'entries' not in envelope and 'receipts' not in envelope


def test_export_csrf_missing_run_and_live_role_revocation(export_case):
    client, ids, _, _, _, url = export_case
    assert client.post(url, headers={'X-CSRF-Token': ''}).status_code == 403
    assert client.post(url.replace(ids['run_id'], str(uuid4()))).status_code == 404
    with SessionLocal() as db:
        assert db.scalar(select(SecurityAuditEvent).where(SecurityAuditEvent.event_type == KIND,
            SecurityAuditEvent.actor_user_id == ids['user_id'])) is None
        db.get(User, ids['user_id']).role = 'admin'
        db.commit()
    assert client.post(url).status_code == 403


@pytest.mark.parametrize('failure', ['write', 'commit'])
def test_export_never_releases_file_when_audit_fails(export_case, monkeypatch, failure):
    client, _, _, _, _, url = export_case
    def fail(*_args, **_kwargs): raise RuntimeError('PRIVATE_ERROR /srv/secret sk-test')
    if failure == 'write': monkeypatch.setattr(security_audit, 'require_event', fail)
    else:
        from sqlalchemy.orm import Session
        monkeypatch.setattr(Session, 'commit', fail)
    response = client.post(url)
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'SECURITY_AUDIT_UNAVAILABLE'
    assert 'content-disposition' not in response.headers
    assert 'PRIVATE_ERROR' not in response.text and '/srv/' not in response.text
    monkeypatch.undo()


def test_export_allowlist_rejects_nested_secrets_and_keeps_repeated_aliases(export_case, monkeypatch):
    from app.generation import diagnostics_export
    client, ids, event, write, path, url = export_case
    good = event('CONTEXT_BUILD_FINISHED', metadata={'estimated_input_tokens': 100})
    write(good)
    original = diagnostics_export.read_timeline
    def tainted(*args, **kwargs):
        result = original(*args, **kwargs)
        result['run']['name'] = 'PRIVATE_NAME'
        result['run']['prompt'] = {'password': 'PRIVATE_PASSWORD'}
        result['entries'][0]['event']['metadata']['nested'] = {'cookies': ['PRIVATE_COOKIE', str(path), ids['user_id']]}
        result['entries'][0]['raw_payload'] = {'api_key': 'PRIVATE_API_KEY'}
        result['extra'] = 'https://PRIVATE_URL.test/'
        return result
    monkeypatch.setattr(diagnostics_export, 'read_timeline', tainted)
    result = client.post(url)
    assert result.status_code == 200
    assert 'PRIVATE_' not in result.text and str(path) not in result.text and ids['user_id'] not in result.text
    assert result.json()['completeness']['state'] == 'partial'


def test_export_one_bounded_timeline_read_and_valid_truncated_document(export_case, monkeypatch):
    from app.generation import diagnostics_export
    client, _, event, write, _, url = export_case
    write(*(event('CONTEXT_BUILD_FINISHED', metadata={'estimated_input_tokens': i}) for i in range(110)))
    original, calls = diagnostics_export.read_timeline, []
    def counted(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)
    monkeypatch.setattr(diagnostics_export, 'read_timeline', counted)
    monkeypatch.setattr(diagnostics_export, 'MAX_EXPORT_BYTES', 5000)
    response = client.post(url)
    assert response.status_code == 200 and len(response.content) <= 5000
    data = response.json()
    assert data['truncated'] is True and data['completeness']['state'] == 'partial'
    assert 'export_size_limit' in data['completeness']['reasons'] and 'timeline_page_limit' in data['completeness']['reasons']
    assert len(data['entries']) < 100 and calls == [{'page_size': 100}]


def test_export_audit_is_committed_before_attachment_construction(export_case, monkeypatch):
    from app.admin import diagnostics_export as route
    client, ids, _, _, _, url = export_case
    original, seen = route.Response, []
    def checked(*args, **kwargs):
        with SessionLocal() as db:
            row = db.scalar(select(SecurityAuditEvent).where(SecurityAuditEvent.event_type == KIND,
                SecurityAuditEvent.actor_user_id == ids['user_id']))
            assert row is not None  # A separate connection must see the commit already.
            seen.append(row.id)
        return original(*args, **kwargs)
    monkeypatch.setattr(route, 'Response', checked)
    assert client.post(url).status_code == 200 and len(seen) == 1


def test_export_rechecks_owner_after_preparation(export_case, monkeypatch):
    from app.admin import diagnostics_export as route
    client, ids, _, _, _, url = export_case
    original = route.prepare_export
    def revoke(*args, **kwargs):
        payload = original(*args, **kwargs)
        with SessionLocal() as db:
            db.get(User, ids['user_id']).role = 'admin'
            db.commit()
        return payload
    monkeypatch.setattr(route, 'prepare_export', revoke)
    response = client.post(url)
    assert response.status_code == 403 and 'content-disposition' not in response.headers


def test_export_audit_resource_and_size_allowlist():
    from app.core.event_catalog import EXPORT_PREPARED
    from app.core.event_contracts import build_event
    for resource, size in [('file', 10), ('generation_run', 524289), ('generation_run', -1)]:
        with pytest.raises(ValueError):
            build_event(EXPORT_PREPARED, level='INFO', status='success', actor_type='user', actor_user_id=str(uuid4()),
                generation_run_id=str(uuid4()), metadata={'source':'http', 'result':'prepared', 'resource_type':resource, 'export_bytes':size})
    event = build_event(EXPORT_PREPARED, level='INFO', status='success', actor_type='user', actor_user_id=str(uuid4()),
        metadata={'source':'http', 'result':'prepared', 'resource_type':'generation_run', 'export_bytes':10})
    with pytest.raises(security_audit.SecurityAuditError): security_audit._values(event)
