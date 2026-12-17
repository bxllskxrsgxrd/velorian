import asyncio
import threading

import pytest

from app.chat import memory
from app.core.database import SessionLocal
from app.generation import generation_worker as worker


def _audit_sessions(monkeypatch, module):
    closed = []
    def factory():
        owner = threading.get_ident()
        db = SessionLocal()
        original = db.close
        def close():
            assert threading.get_ident() == owner
            original()
            closed.append(owner)
        db.close = close
        return db
    monkeypatch.setattr(module, 'SessionLocal', factory)
    return closed


def test_memory_read_allows_loop_progress_and_returns_plain_data(authenticated_client, monkeypatch):
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as db:
        memory.upsert_project_memory(db, user_id, 'database', 'SQLite')
    original = memory.retrieve_relevant_memory
    main_thread = threading.get_ident()
    closed = _audit_sessions(monkeypatch, memory)
    async def scenario():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        def blocked(db, *args, **kwargs):
            assert threading.get_ident() != main_thread
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(2)
            return original(db, *args, **kwargs)
        monkeypatch.setattr(memory, 'retrieve_relevant_memory', blocked)
        task = asyncio.create_task(memory.retrieve_relevant_memory_async(user_id, 'database'))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            assert not task.done()
        finally:
            release.set()
        items = await task
        assert [(x.category, x.name, x.value) for x in items] == [('project', 'database', 'SQLite')]
        assert not hasattr(items[0], '_sa_instance_state')
    asyncio.run(scenario())
    assert len(closed) == 1 and closed[0] != main_thread


def test_memory_write_cancellation_waits_for_session_close(authenticated_client, monkeypatch):
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    async def extract(*args, **kwargs):
        return {'project': {'database': 'SQLite'}, 'preferences': {}, 'decisions': []}
    monkeypatch.setattr(worker, '_extract_memory_patch', extract)
    original = worker.upsert_project_memory
    main_thread = threading.get_ident()
    closed = _audit_sessions(monkeypatch, worker)
    async def scenario():
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        def blocked(db, *args, **kwargs):
            assert threading.get_ident() != main_thread
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(2)
            return original(db, *args, **kwargs)
        monkeypatch.setattr(worker, 'upsert_project_memory', blocked)
        task = asyncio.create_task(worker._extract_and_store_memory(user_id, 'Запомни решение'))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())
    assert len(closed) == 1 and closed[0] != main_thread
    with SessionLocal() as fresh:
        assert memory.read_user_memory(fresh, user_id)['project'] == {'database': 'SQLite'}


def test_saturated_memory_slots_leave_generation_slots_available():
    async def scenario():
        loop = asyncio.get_running_loop()
        full = asyncio.Event()
        release = threading.Event()
        lock = threading.Lock()
        entered = 0
        def blocked():
            nonlocal entered
            with lock:
                entered += 1
                if entered == 2:
                    loop.call_soon_threadsafe(full.set)
            assert release.wait(2)
        jobs = [asyncio.create_task(memory.run_memory_db(blocked)) for _ in range(2)]
        try:
            await asyncio.wait_for(full.wait(), 1)
            assert await asyncio.wait_for(worker._run_generation_db(lambda: 'available'), 1) == 'available'
        finally:
            release.set()
            await asyncio.gather(*jobs)
    asyncio.run(scenario())
