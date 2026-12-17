"""Real PostgreSQL lock waits; no AI requests. Existing isolated service fixture."""
import asyncio
import time

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.chat import memory
from app.core.database import SessionLocal, engine
from app.core.models import StructuredMemoryItem
from app.generation import generation_worker as worker


@pytest.mark.parametrize('operation', ['read', 'write'])
@pytest.mark.parametrize('offload', [False, True], ids=['baseline-sync', 'offloaded'])
def test_memory_real_pg_lock_heartbeat(authenticated_client, monkeypatch, operation, offload):
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as db:
        memory.upsert_project_memory(db, user_id, 'database', 'Original')
    checked_out = engine.pool.checkedout()
    locker = SessionLocal()
    if operation == 'read':
        locker.execute(text('LOCK TABLE structured_memory_items IN ACCESS EXCLUSIVE MODE'))
    else:
        locker.scalar(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user_id).with_for_update())
    async def extract(*args, **kwargs):
        return {'project': {'database': 'Changed', 'new': 'New'}, 'preferences': {}, 'decisions': []}
    monkeypatch.setattr(worker, '_extract_memory_patch', extract)
    async def scenario():
        gaps = []
        running = True
        async def heartbeat():
            last = time.perf_counter()
            while running:
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                gaps.append(now-last)
                last = now
        pulse = asyncio.create_task(heartbeat())
        await asyncio.sleep(0)
        started = time.perf_counter()
        try:
            if offload:
                if operation == 'read':
                    with pytest.raises(DBAPIError):
                        await memory.retrieve_relevant_memory_async(user_id, 'database')
                else:
                    await worker._extract_and_store_memory(user_id, 'Запомни настройки проекта')
            else:
                with SessionLocal() as db, pytest.raises(DBAPIError):
                    if operation == 'read':
                        memory.retrieve_relevant_memory(db, user_id, 'database')
                    else:
                        memory.upsert_project_memory(db, user_id, 'database', 'Changed')
        finally:
            running = False
            await pulse
        return time.perf_counter()-started, max(gaps)
    try:
        duration, gap = asyncio.run(scenario())
    finally:
        locker.rollback()
        locker.close()
    assert duration >= 2.5  # Fixture's real PostgreSQL lock_timeout=3000ms.
    assert (gap < 0.5) if offload else (gap >= 2.5)
    with SessionLocal() as fresh:
        assert memory.read_user_memory(fresh, user_id)['project'] == {'database': 'Original'}
    assert engine.pool.checkedout() == checked_out
    print(f'M2 {operation} offload={offload} SQL_operation={duration:.3f}s max_loop_gap={gap:.3f}s')
