import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import sys
import threading

import pytest
from sqlalchemy import delete, select

from app.chat.memory import read_user_memory
from app.chat.memory_extractions import claim_memory_extraction, interrupt_memory_extractions
from app.chat.memory_tasks import MemoryTaskManager
from app.core.database import SessionLocal
from app.core.models import AIUsageEvent, GenerationRun, MemoryExtractionRun
from app.core.observability import drain_observability_writes
from app.generation import generation_worker as worker
from app.providers import chat_providers
from test_memory_concurrency import sourced_job
from test_memory_extraction import FakeGroq, MemoryExtractionCompletions, EMPTY_PATCH


@pytest.fixture
def memory_job(authenticated_client):
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    conversation = authenticated_client.post('/api/conversations', json={'title': 'Durable'}).json()['conversation']['id']
    return sourced_job('durable-memory', user, conversation, 'Запомни настройки проекта')


def state(job):
    with SessionLocal() as db:
        row = db.get(MemoryExtractionRun, job.run_id)
        return row.status, row.error_code, read_user_memory(db, job.user_id)


@pytest.mark.parametrize('result', ['empty', 'filtered', 'provider-error'])
def test_terminal_results_do_not_repeat_provider(memory_job, monkeypatch, result):
    patch = EMPTY_PATCH if result == 'empty' else {'project': {'password': 'invalid-synthetic'}, 'preferences': {}, 'decisions': []}
    provider = MemoryExtractionCompletions({memory_job.text: patch},
        failing_messages={memory_job.text} if result == 'provider-error' else set())
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    async def scenario():
        for _ in range(2):
            manager = MemoryTaskManager()
            manager.submit(memory_job, worker._process_memory_job)
            await manager.drain()
        await drain_observability_writes()
    asyncio.run(scenario())
    assert len(provider.extraction_calls) == 1
    assert state(memory_job)[0] == ('failed' if result == 'provider-error' else 'completed')
    assert state(memory_job)[2] == EMPTY_PATCH
    with SessionLocal() as db:
        assert len(list(db.scalars(select(AIUsageEvent).where(AIUsageEvent.conversation_id == memory_job.conversation_id)))) == 1


def test_concurrent_claims_and_owner_isolation(memory_job):
    barrier = threading.Barrier(2)
    def claim():
        with SessionLocal() as db:
            barrier.wait(timeout=5)
            return claim_memory_extraction(db, memory_job.user_id, memory_job.run_id)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim) for _ in range(2)]
        assert sorted(f.result(timeout=10) for f in futures) == [False, True]
    with SessionLocal() as db, pytest.raises(ValueError):
        claim_memory_extraction(db, 'wrong-user', memory_job.run_id)


def test_two_managers_cannot_dispatch_same_active_job(memory_job, monkeypatch):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        class Provider(MemoryExtractionCompletions):
            async def create(self, **kwargs):
                entered.set()
                await release.wait()
                return await super().create(**kwargs)
        provider = Provider()
        monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
        first, duplicate = MemoryTaskManager(), MemoryTaskManager()
        try:
            first.submit(memory_job, worker._process_memory_job)
            await asyncio.wait_for(entered.wait(), 2)
            assert state(memory_job)[0] == 'processing'
            duplicate.submit(memory_job, worker._process_memory_job)
            await duplicate.drain()
            assert not first._active[memory_job.run_id][1].done()
        finally:
            release.set()
            await first.drain()
        assert len(provider.extraction_calls) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['fact', 'commit'])
def test_failed_patch_rolls_back_receipt_and_all_facts(memory_job, monkeypatch, failure):
    provider = MemoryExtractionCompletions({memory_job.text: {
        'project': {'database': 'SQLite'}, 'preferences': {'language': 'ru'}, 'decisions': ['Use SQLite']}})
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    def fail(*args, **kwargs):
        raise RuntimeError('synthetic private failure')
    if failure == 'fact':
        monkeypatch.setattr(worker, 'upsert_preference_memory', fail)
    else:
        def factory():
            db = SessionLocal()
            original = db.commit
            def commit():
                if db.scalar(select(MemoryExtractionRun.status).where(
                    MemoryExtractionRun.generation_run_id == memory_job.run_id)) == 'completed':
                    raise RuntimeError('synthetic failure before committing patch and receipt')
                original()
            db.commit = commit
            return db
        monkeypatch.setattr(worker, 'SessionLocal', factory)
    asyncio.run(worker._process_memory_job(memory_job))
    assert state(memory_job) == ('failed', 'PERSISTENCE_UNCONFIRMED', EMPTY_PATCH)
    asyncio.run(worker._process_memory_job(memory_job))
    assert len(provider.extraction_calls) == 1


@pytest.mark.parametrize('phase', ['claim', 'completion'])
def test_uncertain_commit_never_redispatches_ai(memory_job, monkeypatch, phase):
    provider = MemoryExtractionCompletions({memory_job.text: {'project': {'database': 'SQLite'}, 'preferences': {}, 'decisions': []}})
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    injected = []
    def factory():
        db = SessionLocal()
        original = db.commit
        def commit():
            status = db.scalar(select(MemoryExtractionRun.status).where(MemoryExtractionRun.generation_run_id == memory_job.run_id))
            original()
            if not injected and status == ('processing' if phase == 'claim' else 'completed'):
                injected.append(True)
                raise RuntimeError('synthetic lost acknowledgement')
        db.commit = commit
        return db
    monkeypatch.setattr(worker, 'SessionLocal', factory)
    asyncio.run(worker._process_memory_job(memory_job))
    asyncio.run(worker._process_memory_job(memory_job))
    assert injected == [True]
    assert len(provider.extraction_calls) == (0 if phase == 'claim' else 1)
    assert state(memory_job)[0] == ('processing' if phase == 'claim' else 'completed')
    assert state(memory_job)[2]['project'] == ({} if phase == 'claim' else {'database': 'SQLite'})


def test_shutdown_cancels_without_replay_and_restart_reconciles_processing(memory_job, monkeypatch):
    async def scenario():
        entered = asyncio.Event()
        class Provider(MemoryExtractionCompletions):
            async def create(self, **kwargs):
                self.extraction_calls.append(kwargs)
                entered.set()
                await asyncio.Event().wait()
        provider = Provider()
        monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
        manager = MemoryTaskManager()
        manager.submit(memory_job, worker._process_memory_job)
        await asyncio.wait_for(entered.wait(), 2)
        await manager.shutdown(grace_seconds=0)
        assert state(memory_job)[0:2] == ('interrupted', 'CANCELLED')
        await worker._process_memory_job(memory_job)
        assert len(provider.extraction_calls) == 1
    asyncio.run(scenario())
    # Simulate the durable state of a process killed during provider IO.
    with SessionLocal() as db:
        db.get(MemoryExtractionRun, memory_job.run_id).status = 'processing'
        db.commit()
    with SessionLocal() as db:
        assert interrupt_memory_extractions(db) == 1
    assert state(memory_job)[0:2] == ('interrupted', 'PROCESS_RESTARTED')


def test_new_process_preserves_completed_receipt(memory_job, monkeypatch):
    provider = MemoryExtractionCompletions()
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    asyncio.run(worker._process_memory_job(memory_job))
    script = '''
import asyncio, sys
from types import SimpleNamespace
from app.chat.memory_tasks import MemoryJob
from app.providers import chat_providers
from app.generation.generation_worker import _process_memory_job
calls = []
async def forbidden(**kwargs):
    calls.append(True)
    raise RuntimeError("unexpected provider call")
chat_providers.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=forbidden)))
asyncio.run(_process_memory_job(MemoryJob(*sys.argv[1:])))
assert not calls
'''
    result = subprocess.run([sys.executable, '-c', script, memory_job.run_id, memory_job.user_id,
        memory_job.conversation_id, memory_job.correlation_id, memory_job.text],
        env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHON_DOTENV_DISABLED': '1'},
        capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert state(memory_job)[0] == 'completed'


def test_legacy_policy_no_provider_and_receipt_cascade(memory_job, monkeypatch):
    from datetime import datetime, timezone
    provider = MemoryExtractionCompletions()
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    with SessionLocal() as db:
        db.get(GenerationRun, memory_job.run_id).created_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        db.commit()
    asyncio.run(worker._process_memory_job(memory_job))
    assert provider.extraction_calls == []
    assert state(memory_job)[0:2] == ('skipped', 'LEGACY_HISTORY_UNKNOWN')
    with SessionLocal() as db:
        db.execute(delete(GenerationRun).where(GenerationRun.id == memory_job.run_id))
        db.commit()
    with SessionLocal() as db:
        assert db.get(MemoryExtractionRun, memory_job.run_id) is None


def test_claim_database_failure_never_calls_provider(memory_job, monkeypatch):
    provider = MemoryExtractionCompletions()
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    def unavailable():
        raise RuntimeError('synthetic database unavailable')
    monkeypatch.setattr(worker, 'SessionLocal', unavailable)
    asyncio.run(worker._process_memory_job(memory_job))
    assert provider.extraction_calls == []
    with SessionLocal() as db:
        assert db.get(MemoryExtractionRun, memory_job.run_id) is None


def test_cancellation_drains_atomic_completion_without_late_interruption(memory_job, monkeypatch):
    provider = MemoryExtractionCompletions({memory_job.text: {
        'project': {'database': 'SQLite'}, 'preferences': {}, 'decisions': []}})
    monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
    entered, release = threading.Event(), threading.Event()
    original_finish = worker.finish_memory_extraction
    def blocked_finish(db, user, run, status, *args):
        if status == 'completed':
            entered.set()
            assert release.wait(timeout=5)
        return original_finish(db, user, run, status, *args)
    monkeypatch.setattr(worker, 'finish_memory_extraction', blocked_finish)
    async def scenario():
        task = asyncio.create_task(worker._process_memory_job(memory_job))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())
    assert state(memory_job)[0] == 'completed'
    assert state(memory_job)[2]['project'] == {'database': 'SQLite'}
    assert len(provider.extraction_calls) == 1
