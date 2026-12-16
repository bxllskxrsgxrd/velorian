import asyncio
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError

from app.core.database import SessionLocal, engine
from app.core.models import AIUsageEvent, GenerationRun, GenerationRunStatus, Message
from app.core.observability import drain_observability_writes
from app.generation import generation_runs, generation_tasks, generation_routes
from app.providers import chat_providers
from app.main import app
from test_independent_generations import _seed_generation


def orphan(client):
    ids = _seed_generation(client)
    generation_runs.start_generation_run(user_id=ids['user_id'], run_id=ids['run_id'])
    with SessionLocal() as db:
        run = db.get(GenerationRun, ids['run_id'])
        run.idempotency_key = generation_routes._generation_idempotency_key(run.correlation_id)
        db.get(Message, ids['assistant_message_id']).content = 'Saved partial answer'
        db.commit()
    return ids


class Completions:
    calls = 0
    gate = None
    async def create(self, **kwargs):
        self.calls += 1
        async def chunks():
            if self.gate is not None:
                await self.gate.wait()
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content='New answer'))])
            yield SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2))
        return chunks()


def test_new_request_recovers_only_orphan_and_preserves_idempotency(authenticated_client, monkeypatch, caplog):
    ids = orphan(authenticated_client)
    other = orphan(authenticated_client)
    provider = Completions()
    monkeypatch.setattr(chat_providers, 'client', SimpleNamespace(chat=SimpleNamespace(completions=provider)))
    with SessionLocal() as db:
        original_key = db.get(GenerationRun, ids['run_id']).correlation_id
    url = f"/api/conversations/{ids['conversation_id']}/stream"
    repeated_old = authenticated_client.post(url, data={'prompt':'Next'}, headers={'X-Request-ID':original_key})
    assert repeated_old.status_code == 200
    assert provider.calls == 0
    response = authenticated_client.post(url, data={'prompt':'Next'}, headers={'X-Request-ID':'recover-new'})
    assert response.status_code == 200
    assert json.loads(response.text.splitlines()[-1])['type'] == 'done'
    assert provider.calls == 1
    recovery_events = [json.loads(record.getMessage()) for record in caplog.records
                       if record.name == 'velorian.observability' and record.getMessage().startswith('{')]
    assert len([event for event in recovery_events if event.get('event') == 'GENERATION_ORPHAN_RECOVERED'
                and event.get('run_id') == ids['run_id']]) == 1
    assert authenticated_client.post(url, data={'prompt':'Next'}, headers={'X-Request-ID':'recover-new'}).status_code == 200
    assert provider.calls == 1
    authenticated_client.portal.call(drain_observability_writes)
    with SessionLocal() as db:
        run = db.get(GenerationRun, ids['run_id'])
        message = db.get(Message, ids['assistant_message_id'])
        assert run.status == GenerationRunStatus.INTERRUPTED
        assert message.status == 'cancelled' and message.content == 'Saved partial answer'
        assert db.get(GenerationRun, other['run_id']).status == GenerationRunStatus.RUNNING
        assert db.scalar(select(func.count(GenerationRun.id)).where(GenerationRun.conversation_id == ids['conversation_id'])) == 2
        assert db.scalar(select(func.count(Message.id)).where(Message.conversation_id == ids['conversation_id'])) == 4
        assert db.scalar(select(func.count(AIUsageEvent.id)).where(AIUsageEvent.conversation_id == ids['conversation_id'], AIUsageEvent.purpose == 'chat')) == 1


def test_recovery_write_failure_does_not_start_new_generation(authenticated_client, monkeypatch, caplog):
    ids = orphan(authenticated_client)
    provider = Completions()
    monkeypatch.setattr(chat_providers, 'client', SimpleNamespace(chat=SimpleNamespace(completions=provider)))
    def fail(**_kwargs):
        raise OperationalError('PRIVATE SQL', {}, sqlite3.OperationalError('database is locked'))
    monkeypatch.setattr(generation_routes, 'interrupt_orphaned_generation_runs', fail)
    response = authenticated_client.post(f"/api/conversations/{ids['conversation_id']}/stream", data={'prompt':'Next'})
    assert response.status_code == 503 and 'PRIVATE SQL' not in response.text
    assert provider.calls == 0
    failures = [json.loads(record.getMessage()) for record in caplog.records
                if record.name == 'velorian.observability' and record.getMessage().startswith('{')]
    failure, = [event for event in failures if event.get('event') == 'GENERATION_ORPHAN_RECOVERY_FAILED'
                and event.get('run_id') == ids['run_id']]
    assert failure['error_stage'] == 'state_recovery'
    assert failure['exception_type'] == 'OperationalError'
    with SessionLocal() as db:
        assert db.get(GenerationRun, ids['run_id']).status == GenerationRunStatus.RUNNING
        assert db.scalar(select(func.count(Message.id)).where(Message.conversation_id == ids['conversation_id'])) == 2


def test_another_user_cannot_trigger_recovery(authenticated_client):
    ids = orphan(authenticated_client)
    response = authenticated_client.post('/api/auth/register', json={
        'login': 'different-recovery-user', 'email':'different-recovery@example.com', 'password':'strong-password',
    })
    assert response.status_code == 200
    authenticated_client.headers['X-CSRF-Token'] = response.json()['csrfToken']
    response = authenticated_client.post(f"/api/conversations/{ids['conversation_id']}/stream", data={'prompt':'Next'})
    assert response.status_code == 404
    with SessionLocal() as db:
        assert db.get(GenerationRun, ids['run_id']).status == GenerationRunStatus.RUNNING


@pytest.mark.parametrize('terminal', [GenerationRunStatus.STOPPED, GenerationRunStatus.COMPLETED])
def test_scoped_recovery_never_overwrites_a_terminal_winner(authenticated_client, terminal):
    ids = orphan(authenticated_client)
    generation_runs.finalize_generation_run(user_id=ids['user_id'], run_id=ids['run_id'],
        status=terminal, assistant_content='Terminal winner content')
    for _ in range(2):
        assert generation_runs.interrupt_orphaned_generation_runs(user_id=ids['user_id'],
            conversation_id=ids['conversation_id'], run_id=ids['run_id']) == []
    with SessionLocal() as db:
        assert db.get(GenerationRun, ids['run_id']).status == terminal
        assert db.get(Message, ids['assistant_message_id']).content == 'Terminal winner content'


def test_scoped_recovery_is_idempotent_and_user_scoped(authenticated_client):
    ids = orphan(authenticated_client)
    assert generation_runs.interrupt_orphaned_generation_runs(user_id='other-user',
        conversation_id=ids['conversation_id'], run_id=ids['run_id']) == []
    assert generation_runs.interrupt_orphaned_generation_runs(user_id=ids['user_id'],
        conversation_id='other-chat', run_id=ids['run_id']) == []
    assert generation_runs.interrupt_orphaned_generation_runs(user_id=ids['user_id'],
        conversation_id=ids['conversation_id'], run_id=ids['run_id']) == [ids['run_id']]
    assert generation_runs.interrupt_orphaned_generation_runs(user_id=ids['user_id'],
        conversation_id=ids['conversation_id'], run_id=ids['run_id']) == []


@pytest.mark.parametrize('same_id', [True, False])
def test_concurrent_new_requests_recover_once_without_duplicate_ai(authenticated_client, monkeypatch, same_id):
    ids = orphan(authenticated_client)
    startup_waiting, second_entered, release_provider = asyncio.Event(), asyncio.Event(), asyncio.Event()
    provider = Completions()
    provider.gate = release_provider
    original_request_id = generation_routes._request_id
    seen = set()
    def observe(request):
        seen.add(id(request))
        if len(seen) == 2:
            second_entered.set()
        return original_request_id(request)
    async def gated_summary(*_args, **_kwargs):
        startup_waiting.set()
        await second_entered.wait()
        return False
    monkeypatch.setattr(generation_routes, '_request_id', observe)
    monkeypatch.setattr(generation_routes, '_update_branch_summary', gated_summary)
    # Gate an await in startup to expose the interval before manager registration.
    monkeypatch.setattr(chat_providers, 'client', SimpleNamespace(chat=SimpleNamespace(completions=provider)))
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
            base_url='http://testserver', cookies=dict(authenticated_client.cookies), headers=dict(authenticated_client.headers)) as client:
            url = f"/api/conversations/{ids['conversation_id']}/stream"
            first = asyncio.create_task(client.post(url, data={'prompt':'Next'}, headers={'X-Request-ID':'concurrent-recovery'}))
            await asyncio.wait_for(startup_waiting.wait(), timeout=3)
            second = asyncio.create_task(client.post(url, data={'prompt':'Next'}, headers={'X-Request-ID':'concurrent-recovery' if same_id else 'different-recovery'}))
            await asyncio.wait_for(second_entered.wait(), timeout=3)
            if not same_id:
                second_response = await asyncio.wait_for(second, timeout=3)
                assert second_response.status_code == 409
            release_provider.set()
            first_response = await asyncio.wait_for(first, timeout=3)
            second_response = await asyncio.wait_for(second, timeout=3)
            assert first_response.status_code == 200
            assert second_response.status_code == (200 if same_id else 409)
    authenticated_client.portal.call(scenario)
    assert provider.calls == 1
    authenticated_client.portal.call(drain_observability_writes)
    with SessionLocal() as db:
        assert db.get(GenerationRun, ids['run_id']).status == GenerationRunStatus.INTERRUPTED
        assert db.scalar(select(func.count(GenerationRun.id)).where(GenerationRun.conversation_id == ids['conversation_id'])) == 2
        assert db.scalar(select(func.count(Message.id)).where(Message.conversation_id == ids['conversation_id'])) == 4
        assert db.scalar(select(func.count(AIUsageEvent.id)).where(AIUsageEvent.conversation_id == ids['conversation_id'], AIUsageEvent.purpose == 'chat')) == 1


@pytest.mark.parametrize('terminal', [GenerationRunStatus.STOPPED, GenerationRunStatus.COMPLETED])
def test_terminal_commit_between_recovery_read_and_update_is_preserved(authenticated_client, terminal):
    ids = orphan(authenticated_client)
    injected = False
    def competing_terminal(_connection, _cursor, statement, _parameters, _context, _many):
        nonlocal injected
        if not injected and statement.startswith('UPDATE generation_runs'):
            injected = True
            generation_runs.finalize_generation_run(user_id=ids['user_id'], run_id=ids['run_id'],
                status=terminal, assistant_content='Concurrent terminal text')
    event.listen(engine, 'before_cursor_execute', competing_terminal)
    try:
        assert generation_runs.interrupt_orphaned_generation_runs(user_id=ids['user_id'],
            conversation_id=ids['conversation_id'], run_id=ids['run_id']) == []
    finally:
        event.remove(engine, 'before_cursor_execute', competing_terminal)
    assert injected
    with SessionLocal() as db:
        assert db.get(GenerationRun, ids['run_id']).status == terminal
        assert db.get(Message, ids['assistant_message_id']).content == 'Concurrent terminal text'
