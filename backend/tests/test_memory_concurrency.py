import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.chat.memory import read_user_memory
from app.chat.memory_tasks import MemoryJob, MemoryTaskManager
from app.core.database import SessionLocal
from app.core.models import AIUsageEvent, Conversation, GenerationRun, Message, StructuredMemoryItem, User
from app.core.observability import drain_observability_writes
from app.generation import generation_worker as worker
from app.core.models import GenerationRunStatus
from app.providers import chat_providers
from test_independent_generations import _seed_generation, _spec
from test_memory_extraction import FakeGroq, MemoryExtractionCompletions
from test_memory_provenance import make_source


def patch(value):
    return {'project': {}, 'preferences': {'language': value}, 'decisions': ['Use SQLite']}


def sourced_job(key, user, conversation, text):
    with SessionLocal() as db:
        source = make_source(db, user, datetime.now(timezone.utc), conversation_id=conversation)
        db.commit()
    return MemoryJob(source.generation_run_id, user, conversation, key, text)


def test_reprocessing_completed_generation_does_not_call_ai_again(authenticated_client, monkeypatch):
    ids = _seed_generation(authenticated_client)
    text = 'Запомни язык Python'
    provider = MemoryExtractionCompletions({text: patch('Python')})
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    async def scenario():
        manager = MemoryTaskManager()
        monkeypatch.setattr(worker, 'memory_task_manager', manager)
        spec = replace(_spec(ids), user_message_content=text)
        events = []
        for _ in range(2):
            await worker._execute_chat_generation(spec, lambda event: events.append(json.loads(event)),
                lambda: GenerationRunStatus.INTERRUPTED)
            await manager.drain()
        await drain_observability_writes()
        assert len(provider.stream_calls) == len(provider.extraction_calls) == 1
        with SessionLocal() as fresh:
            usage = list(fresh.scalars(select(AIUsageEvent).where(AIUsageEvent.conversation_id == ids['conversation_id'])))
            assert sum(e.purpose == 'chat' for e in usage) == 1
            assert sum(e.purpose == 'memory_extraction' for e in usage) == 1
            assert read_user_memory(fresh, ids['user_id']) == patch('Python')
    asyncio.run(scenario())


def test_http_duplicate_reconnect_retry_and_edit_have_distinct_semantics(authenticated_client, monkeypatch):
    first, edited = 'Запомни язык Python', 'Запомни язык TypeScript'
    provider = MemoryExtractionCompletions({first: patch('Python'), edited: patch('TypeScript')})
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    manager = MemoryTaskManager()
    monkeypatch.setattr(worker, 'memory_task_manager', manager)
    conversation = authenticated_client.post('/api/conversations', json={'title': 'Idempotency'}).json()['conversation']['id']
    url = f'/api/conversations/{conversation}/stream'
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    def send(key, data):
        response = authenticated_client.post(url, data=data, headers={'X-Request-ID': key})
        assert response.status_code == 200 and '"type": "done"' in response.text
        authenticated_client.portal.call(manager.drain)
        return json.loads(response.text.splitlines()[0])
    meta = send('original', {'prompt': first})
    send('original', {'prompt': first})
    reconnect = authenticated_client.get(f"/api/generation-runs/{meta['generationRunId']}/stream", params={
        'conversation_id': conversation, 'assistant_message_id': meta['assistantMessageId']})
    assert reconnect.status_code == 200
    assert len(provider.stream_calls) == len(provider.extraction_calls) == 1
    with SessionLocal() as fresh:
        original = fresh.scalar(select(Message).where(Message.conversation_id == conversation, Message.role == 'user'))
        original_id = original.id
        before = [(i.id, i.value, i.updated_at) for i in fresh.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user_id))]
    # A transport replay/reconnect must leave even modification timestamps intact.
    send('original', {'prompt': first})
    with SessionLocal() as fresh:
        assert [(i.id, i.value, i.updated_at) for i in fresh.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user_id))] == before
    send('retry', {'retry_message_id': original_id})
    with SessionLocal() as fresh:
        after = [(i.id, i.value) for i in fresh.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user_id))]
        assert sorted(after) == sorted((i, v) for i, v, _ in before)
    send('edit', {'edit_message_id': original_id, 'prompt': edited})
    authenticated_client.portal.call(drain_observability_writes)
    assert len(provider.stream_calls) == len(provider.extraction_calls) == 3
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as fresh:
        assert read_user_memory(fresh, user_id) == patch('TypeScript')
        assert len(list(fresh.scalars(select(GenerationRun).where(GenerationRun.conversation_id == conversation)))) == 3
        events = list(fresh.scalars(select(AIUsageEvent).where(AIUsageEvent.conversation_id == conversation)))
        for purpose in ('chat', 'memory_extraction'):
            matching = [e for e in events if e.purpose == purpose]
            assert len(matching) == 3
            assert {e.correlation_id for e in matching} == {'original', 'retry', 'edit'}


def test_serialized_persistence_deduplicates_decisions_and_isolates_users(authenticated_client, monkeypatch):
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as fresh:
        other = User(email='concurrent@example.com', login='concurrent', password_hash='hash')
        fresh.add(other)
        fresh.commit()
        other_id = other.id
        conversations = [Conversation(user_id=owner, title='Concurrent Memory') for owner in (user_id, other_id)]
        fresh.add_all(conversations)
        fresh.commit()
        conversation, other_conversation = [item.id for item in conversations]
    old, new, independent = 'Запомни старый язык', 'Запомни новый язык', 'Запомни другой язык'
    jobs = [sourced_job(key, owner, conv, text) for key, owner, conv, text in (
        ('old', user_id, conversation, old), ('new', user_id, conversation, new),
        ('other', other_id, other_conversation, independent))]
    async def scenario():
        entered, release, other_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        order = []
        class Provider(MemoryExtractionCompletions):
            async def create(self, **kwargs):
                if kwargs['messages'][1]['content'] == old:
                    entered.set()
                    await release.wait()
                return await super().create(**kwargs)
        provider = Provider({old: patch('old'), new: patch('new'), independent: patch('other')})
        monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
        manager = MemoryTaskManager()
        async def process(job):
            await worker._process_memory_job(job)
            order.append(job.correlation_id)
            if job.user_id == other_id:
                other_done.set()
        try:
            assert manager.submit(jobs[0], process)
            await asyncio.wait_for(entered.wait(), 2)
            assert manager.submit(jobs[1], process)
            assert manager.submit(jobs[2], process)
            await asyncio.wait_for(other_done.wait(), 2)
            assert order == ['other']
            with SessionLocal() as fresh:
                assert read_user_memory(fresh, other_id) == patch('other')
                assert read_user_memory(fresh, user_id)['preferences'] == {}
        finally:
            release.set()
            await manager.drain()
        assert order == ['other', 'old', 'new']
        assert len(provider.extraction_calls) == 3
        await drain_observability_writes()
        with SessionLocal() as fresh:
            assert read_user_memory(fresh, user_id) == patch('new')
            assert read_user_memory(fresh, other_id) == patch('other')
            events = list(fresh.scalars(select(AIUsageEvent).where(
                AIUsageEvent.purpose == 'memory_extraction', AIUsageEvent.conversation_id.in_([conversation, other_conversation]))))
            assert sorted((e.user_id, e.correlation_id) for e in events) == sorted([
                (user_id, 'old'), (user_id, 'new'), (other_id, 'other')])
    asyncio.run(scenario())


def test_failed_extraction_does_not_block_next_job(authenticated_client, monkeypatch):
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    failing, succeeding = 'Запомни первый язык', 'Запомни второй язык'
    provider = MemoryExtractionCompletions({succeeding: patch('new')}, failing_messages={failing})
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    conversation = authenticated_client.post('/api/conversations', json={'title': 'Failure'}).json()['conversation']['id']
    jobs = [sourced_job(key, user_id, conversation, text) for key, text in [('failed', failing), ('success', succeeding)]]
    async def scenario():
        manager = MemoryTaskManager()
        for job in jobs:
            manager.submit(job, worker._process_memory_job)
        await manager.drain()
        assert not manager._active and not manager._pending
        assert len(provider.extraction_calls) == 2
        await drain_observability_writes()
        with SessionLocal() as fresh:
            assert read_user_memory(fresh, user_id) == patch('new')
            events = list(fresh.scalars(select(AIUsageEvent).where(AIUsageEvent.conversation_id == conversation)))
            assert sorted((e.correlation_id, e.status) for e in events) == [('failed', 'error'), ('success', 'success')]
    asyncio.run(scenario())


def test_finished_memory_job_replay_does_not_repeat_extraction(authenticated_client, monkeypatch):
    """Internal replay remains idempotent after recreating the in-memory manager."""
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    conversation = authenticated_client.post('/api/conversations', json={'title': 'Replay'}).json()['conversation']['id']
    text = 'Запомни язык Python'
    provider = MemoryExtractionCompletions({text: patch('Python')})
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    job = sourced_job('same-request', user_id, conversation, text)
    async def scenario():
        manager = MemoryTaskManager()
        snapshots = []
        for _ in range(2):
            manager = MemoryTaskManager()
            assert manager.submit(job, worker._process_memory_job)
            await manager.drain()
            with SessionLocal() as fresh:
                snapshots.append(sorted((item.id, item.category, item.name, item.value)
                    for item in fresh.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user_id))))
        # Both durable facts and the actual number of AI attempts are unchanged.
        assert snapshots[0] == snapshots[1]
        assert len(snapshots[1]) == 2
        assert len(provider.extraction_calls) == 1
        await drain_observability_writes()
        with SessionLocal() as fresh:
            events = list(fresh.scalars(select(AIUsageEvent).where(AIUsageEvent.conversation_id == conversation)))
            assert len(events) == 1
            assert {e.correlation_id for e in events} == {'same-request'}
    asyncio.run(scenario())


def test_reverse_generation_completion_preserves_newer_source(authenticated_client, monkeypatch):
    """Source message chronology must win over generation completion order."""
    old_ids, new_ids = _seed_generation(authenticated_client), _seed_generation(authenticated_client)
    old, new = 'Запомни старый язык', 'Запомни новый язык'
    with SessionLocal() as db:
        timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
        db.get(Message, old_ids['user_message_id']).created_at = timestamp
        db.get(Message, new_ids['user_message_id']).created_at = timestamp + timedelta(seconds=1)
        db.commit()
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        class Provider(MemoryExtractionCompletions):
            async def create(self, **kwargs):
                if kwargs.get('stream') and kwargs['messages'][0]['content'] == old:
                    entered.set()
                    await release.wait()
                return await super().create(**kwargs)
        provider = Provider({old: patch('old'), new: patch('new')})
        monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
        manager = MemoryTaskManager()
        monkeypatch.setattr(worker, 'memory_task_manager', manager)
        async def generate(ids, text):
            await worker._execute_chat_generation(replace(_spec(ids), user_message_content=text,
                ai_messages=[{'role': 'user', 'content': text}]), lambda event: None,
                lambda: GenerationRunStatus.INTERRUPTED)
        old_task = asyncio.create_task(generate(old_ids, old))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await generate(new_ids, new)
            await manager.drain()
            with SessionLocal() as fresh:
                assert read_user_memory(fresh, old_ids['user_id']) == patch('new')
        finally:
            release.set()
            await old_task
            await manager.drain()
        with SessionLocal() as fresh:
            assert read_user_memory(fresh, old_ids['user_id']) == patch('new')
            assert all(fresh.get(GenerationRun, ids['run_id']).status == GenerationRunStatus.COMPLETED
                for ids in (old_ids, new_ids))
        assert len(provider.stream_calls) == len(provider.extraction_calls) == 2
    asyncio.run(scenario())
