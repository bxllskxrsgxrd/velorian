import asyncio
import json
from dataclasses import replace

from sqlalchemy import select
from app.chat.memory import read_user_memory
from app.chat.memory_tasks import MemoryJob, MemoryTaskManager
from app.core.database import SessionLocal
from app.core.models import AIUsageEvent, GenerationRun
from app.core.observability import drain_observability_writes
from app.generation.generation_tasks import generation_task_manager
from app.generation import generation_worker as worker
from app.core.models import GenerationRunStatus
from app.providers import chat_providers
from test_independent_generations import _seed_generation, _spec
from test_memory_extraction import MemoryExtractionCompletions, FakeGroq


def test_done_and_worker_exit_do_not_wait_for_memory(authenticated_client, monkeypatch):
    ids = _seed_generation(authenticated_client)
    async def scenario():
        manager = MemoryTaskManager()
        monkeypatch.setattr(worker, 'memory_task_manager', manager)
        entered, release = asyncio.Event(), asyncio.Event()
        async def extract(*args, **kwargs):
            entered.set()
            await release.wait()
        async def stream(*args, **kwargs):
            yield 'Answer'
        monkeypatch.setattr(worker, '_extract_and_store_memory', extract)
        monkeypatch.setattr(worker, '_stream_ai_deltas', stream)
        events = []
        spec = replace(_spec(ids), user_message_content='Запомни решение')
        generation = asyncio.create_task(worker._execute_chat_generation(
            spec, lambda event: events.append(json.loads(event)), lambda: GenerationRunStatus.INTERRUPTED))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            assert [e['type'] for e in events].count('done') == 1
            assert generation.done()
        finally:
            release.set()
            await generation
            await manager.drain()
    asyncio.run(scenario())


def _job(run, user='user'):
    return MemoryJob(run, user, 'conversation', run, 'Запомни решение')


def test_user_fifo_other_users_concurrency_and_cleanup():
    async def scenario():
        manager = MemoryTaskManager(concurrency=2, queue_limit=3)
        first_entered, other_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        order = []
        values = {}
        async def process(job):
            if job.run_id == 'old':
                first_entered.set()
                await release.wait()
            elif job.user_id == 'other':
                other_entered.set()
            values[job.user_id] = job.run_id
            order.append(job.run_id)
        manager.submit(_job('old'), process)
        await first_entered.wait()
        manager.submit(_job('new'), process)
        manager.submit(_job('independent', 'other'), process)
        await asyncio.wait_for(other_entered.wait(), 1)
        assert order == ['independent']
        assert len(manager._active) <= 2
        release.set()
        await manager.drain()
        assert order == ['independent', 'old', 'new']
        assert values == {'other': 'independent', 'user': 'new'}
        assert not manager._active and not manager._pending
    asyncio.run(scenario())


def test_capacity_overflow_dedup_failure_and_shutdown(caplog):
    async def scenario():
        manager = MemoryTaskManager(concurrency=1, queue_limit=1)
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        async def blocked(job):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        assert manager.submit(_job('first'), blocked)
        await entered.wait()
        assert not manager.submit(_job('first'), blocked)
        assert manager.submit(_job('queued'), blocked)
        assert not manager.submit(_job('overflow'), blocked)
        assert len(manager._active) == len(manager._pending) == 1
        await manager.shutdown(grace_seconds=0)
        assert cancelled.is_set()
        assert not manager._active and not manager._pending
        assert not manager.submit(_job('closed'), blocked)
        manager.start()
        async def fail(job):
            raise RuntimeError('PRIVATE MEMORY CONTENT')
        manager.submit(_job('failed'), fail)
        await manager.drain()
        assert not manager._active
    asyncio.run(scenario())
    logs = '\n'.join(record.getMessage() for record in caplog.records)
    assert 'MEMORY_JOB_SKIPPED' in logs and 'MEMORY_JOB_FAILED' in logs
    assert 'PRIVATE MEMORY CONTENT' not in logs and 'Запомни' not in logs


def test_shutdown_drains_sql_cancellation_before_releasing_user():
    async def scenario():
        manager = MemoryTaskManager()
        entered, cancelling, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def draining(job):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelling.set()
                await finish.wait()  # Models M.2's transaction drain.
        manager.submit(_job('sql'), draining)
        await entered.wait()
        closing = asyncio.create_task(manager.shutdown(grace_seconds=0))
        await cancelling.wait()
        assert not closing.done() and manager._active
        finish.set()
        await closing
        assert not manager._active
    asyncio.run(scenario())


def test_http_done_next_request_reconnect_and_usage_while_memory_is_blocked(authenticated_client, monkeypatch):
    manager = MemoryTaskManager()
    monkeypatch.setattr(worker, 'memory_task_manager', manager)
    entered, release = asyncio.Event(), asyncio.Event()
    first_text, next_text = 'Запомни первое решение', 'Запомни новое решение'
    class Provider(MemoryExtractionCompletions):
        async def create(self, **kwargs):
            if kwargs.get('response_format') and kwargs['messages'][1]['content'] == first_text:
                entered.set()
                await release.wait()
            return await super().create(**kwargs)
    provider = Provider({
        first_text: {'project': {'database': 'old'}, 'preferences': {}, 'decisions': []},
        next_text: {'project': {'database': 'new'}, 'preferences': {}, 'decisions': []},
    })
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    conversation = authenticated_client.post('/api/conversations', json={'title': 'Memory background'}).json()['conversation']['id']
    url = f'/api/conversations/{conversation}/stream'
    try:
        first = authenticated_client.post(url, data={'prompt': first_text}, headers={'X-Request-ID': 'memory-first'})
        assert first.status_code == 200
        first_events = [json.loads(line) for line in first.text.splitlines()]
        assert [e['type'] for e in first_events].count('done') == 1
        authenticated_client.portal.call(entered.wait)
        meta = first_events[0]
        assert not generation_task_manager.has_task(meta['generationRunId'])
        second = authenticated_client.post(url, data={'prompt': next_text}, headers={'X-Request-ID': 'memory-next'})
        assert second.status_code == 200 and '"type": "done"' in second.text
        reconnect = authenticated_client.get(f"/api/generation-runs/{meta['generationRunId']}/stream", params={
            'conversation_id': conversation, 'assistant_message_id': meta['assistantMessageId']})
        assert reconnect.status_code == 200
        assert len(provider.stream_calls) == 2
        user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
        with SessionLocal() as db:
            assert read_user_memory(db, user_id)['project'] == {}
            assert {r.status for r in db.scalars(select(GenerationRun).where(GenerationRun.conversation_id == conversation))} == {GenerationRunStatus.COMPLETED}
    finally:
        authenticated_client.portal.call(release.set)
        authenticated_client.portal.call(manager.drain)
    authenticated_client.portal.call(drain_observability_writes)
    assert len(provider.extraction_calls) == 2
    with SessionLocal() as db:
        assert read_user_memory(db, user_id)['project'] == {'database': 'new'}
        usage = list(db.scalars(select(AIUsageEvent).where(AIUsageEvent.conversation_id == conversation)))
        assert sum(e.purpose == 'chat' for e in usage) == 2
        memory_usage = [e for e in usage if e.purpose == 'memory_extraction']
        assert len(memory_usage) == 2 and {e.correlation_id for e in memory_usage} == {'memory-first', 'memory-next'}


def test_failed_or_cancelled_generation_never_schedules_memory(authenticated_client, monkeypatch):
    async def scenario(ids, cancelled):
        manager = MemoryTaskManager()
        monkeypatch.setattr(worker, 'memory_task_manager', manager)
        called = []
        async def extract(*args, **kwargs):
            called.append(True)
        async def stream(*args, **kwargs):
            if cancelled:
                raise asyncio.CancelledError()
            raise RuntimeError('mock provider failure')
            yield ''
        monkeypatch.setattr(worker, '_extract_and_store_memory', extract)
        monkeypatch.setattr(worker, '_stream_ai_deltas', stream)
        await worker._execute_chat_generation(replace(_spec(ids), user_message_content='Запомни решение'),
            lambda event: None, lambda: GenerationRunStatus.STOPPED)
        await manager.drain()
        assert called == [] and not manager._pending and not manager._active
    for cancelled in (False, True):
        ids = _seed_generation(authenticated_client)
        asyncio.run(scenario(ids, cancelled))
