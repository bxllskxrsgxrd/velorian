import asyncio
import json
import sqlite3
from sqlalchemy.exc import OperationalError

from app.core.database import SessionLocal
from app.core.models import GenerationRun, GenerationRunStatus, Message
from app.generation import generation_tasks, generation_routes
from app.generation.generation_runs import start_generation_run
from test_independent_generations import _seed_generation


def test_missing_task_ends_read_only_subscription_with_partial_and_error(authenticated_client, caplog):
    ids = _seed_generation(authenticated_client)
    start_generation_run(user_id=ids['user_id'], run_id=ids['run_id'])
    with SessionLocal() as db:
        db.get(Message, ids['assistant_message_id']).content = 'Saved partial'
        db.commit()
    response = authenticated_client.get(f"/api/generation-runs/{ids['run_id']}/stream", params={
        'conversation_id': ids['conversation_id'], 'assistant_message_id': ids['assistant_message_id'],
    })
    events = [json.loads(line) for line in response.text.splitlines()]
    assert events[0]['type'] == 'snapshot' and events[0]['content'] == 'Saved partial'
    assert events[0]['status'] == 'running'
    assert events[-1]['type'] == 'error'
    diagnostics = [json.loads(record.getMessage()) for record in caplog.records
                   if record.name == 'velorian.observability' and record.getMessage().startswith('{')]
    linked = [event for event in diagnostics if event.get('run_id') == ids['run_id']]
    assert any(event['event'] == 'GENERATION_SUBSCRIPTION_OPENED' and event['subscription_type'] == 'reconnect'
               for event in linked)
    assert any(event['event'] == 'GENERATION_SNAPSHOT_SENT' for event in linked)
    assert any(event['event'] == 'GENERATION_TASK_MISSING' for event in linked)
    assert any(event['event'] == 'GENERATION_SUBSCRIPTION_CLOSED' and event['close_reason'] == 'terminal_error'
               for event in linked)
    with SessionLocal() as db:
        assert db.get(GenerationRun, ids['run_id']).status == GenerationRunStatus.RUNNING
        assert db.get(Message, ids['assistant_message_id']).status == 'streaming'


def test_reconnect_waits_for_registration_then_sees_task_completion(authenticated_client):
    ids = _seed_generation(authenticated_client)
    async def scenario():
        from app.core.models import User
        manager = generation_tasks.generation_task_manager
        pending = asyncio.Event()
        release = asyncio.Event()
        finish = asyncio.Event()
        async def creator():
            with SessionLocal() as db:
                run = db.get(GenerationRun, ids['run_id'])
                key = run.idempotency_key
            async with manager.serialize_request(ids['user_id'], key):
                pending.set()
                await release.wait()
                async def worker(publish, _cancel):
                    await finish.wait()
                    publish(generation_tasks._event('delta', content='Live partial'))
                    publish(generation_tasks._event('done', messageId=ids['assistant_message_id']))
                queue = manager.start(ids['run_id'], worker, assistant_message_id=ids['assistant_message_id'])
                manager.unsubscribe(ids['run_id'], queue)
        creator_task = asyncio.create_task(creator())
        await pending.wait()
        with SessionLocal() as db:
            user = db.get(User, ids['user_id'])
            response_task = asyncio.create_task(generation_routes.reconnect_generation_stream(
                ids['run_id'], ids['conversation_id'], ids['assistant_message_id'], user, db))
            await asyncio.sleep(0)
            assert not response_task.done()
            release.set()
            await creator_task
            response = await response_task
            finish.set()
            events = [json.loads(chunk) async for chunk in response.body_iterator]
            assert any(event['type'] in {'done','snapshot'} for event in events)
            assert not any(event['type'] == 'error' for event in events)
    asyncio.run(scenario())


def test_reconnect_database_failure_is_safe_and_retryable(authenticated_client, monkeypatch):
    ids = _seed_generation(authenticated_client)
    def unavailable(*_args, **_kwargs):
        raise OperationalError('PRIVATE SQL', {'secret':'PRIVATE PARAMS'}, sqlite3.OperationalError('database is locked'))
    monkeypatch.setattr(generation_routes, '_generation_scope', unavailable)
    response = authenticated_client.get(f"/api/generation-runs/{ids['run_id']}/stream", params={
        'conversation_id': ids['conversation_id'], 'assistant_message_id': ids['assistant_message_id'],
    })
    assert response.status_code == 503
    assert 'PRIVATE' not in response.text
