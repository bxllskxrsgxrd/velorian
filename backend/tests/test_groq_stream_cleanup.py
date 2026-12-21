import asyncio
from contextlib import aclosing, suppress
from dataclasses import replace
import json
import pytest
from groq import APIError
from sqlalchemy import text
from app.core.config import settings
from app.core.database import engine
from app.core.errors import AppError
from app.providers import chat_providers, paid_calls
from app.generation import generation_worker, generation_tasks
from app.core.models import GenerationRunStatus
from groq_cleanup_transport import groq_transport
from test_independent_generations import _seed_generation, _spec


@pytest.fixture
def scope(authenticated_client):
    c=authenticated_client
    return c,c.get('/api/auth/me').json()['user']['id'],c.post('/api/conversations',json={'title':'Groq cleanup'}).json()['conversation']['id']


def test_normal_sdk_completion_closes_response(scope,monkeypatch):
    c,user,conversation=scope
    async def scenario():
        async with groq_transport(monkeypatch,user,conversation,mode='success') as h:
            assert [v async for v in h.deltas()]==['partial']
            assert h.response.is_closed and h.closed
    c.portal.call(scenario)


@pytest.mark.parametrize('wrapped',[False,True])
def test_abandoned_iterator_and_consumer_error_close_response(scope,monkeypatch,wrapped):
    c,user,conversation=scope
    async def scenario():
        async with groq_transport(monkeypatch,user,conversation) as h:
            with pytest.raises(ValueError,match='consumer failed'):
                async with aclosing(h.deltas(wrapped)) as stream:
                    assert await anext(stream)=='partial';raise ValueError('consumer failed')
            assert h.closed
    c.portal.call(scenario)


@pytest.mark.parametrize(('mode','expected'),[('provider-error',APIError),('bad-chunk',AttributeError),('io-error',OSError)])
@pytest.mark.parametrize('close_fails',[False,True])
def test_provider_or_chunk_error_is_preserved_and_response_close_attempted(scope,monkeypatch,mode,expected,close_fails):
    c,user,conversation=scope
    async def scenario():
        error=RuntimeError('cleanup failed') if close_fails else None
        async with groq_transport(monkeypatch,user,conversation,mode=mode,close_error=error) as h:
            with pytest.raises(expected):
                async for _ in h.deltas():pass
            assert h.close_attempts==1
            assert h.closed is not close_fails
    c.portal.call(scenario)


@pytest.mark.parametrize('mode',['blocked','before-first'])
def test_repeated_cancellation_waits_for_one_owned_close(scope,monkeypatch,mode):
    c,user,conversation=scope
    async def scenario():
        async with groq_transport(monkeypatch,user,conversation,mode=mode,slow_close=True) as h:
            async def consume():
                async for _ in h.deltas():pass
            task=asyncio.create_task(consume())
            try:
                await asyncio.wait_for(h.waiting.wait(),1);task.cancel()
                await asyncio.wait_for(h.closing.wait(),1)
                for _ in range(3):task.cancel();await asyncio.sleep(0)
                assert not task.done(), 'Cancellation abandoned the in-progress close'
                h.release.set()
                with pytest.raises(asyncio.CancelledError):await task
                assert h.closed and h.close_attempts==1
            finally:
                h.release.set();task.cancel()
                with suppress(asyncio.CancelledError):await task
    c.portal.call(scenario)


def test_cancellation_keeps_primary_error_when_close_fails(scope,monkeypatch):
    c,user,conversation=scope
    async def scenario():
        async with groq_transport(monkeypatch,user,conversation,close_error=RuntimeError('close failed')) as h:
            async def consume():
                async for _ in h.deltas():pass
            task=asyncio.create_task(consume());await h.waiting.wait();task.cancel()
            with pytest.raises(asyncio.CancelledError):await task
            assert h.close_attempts==1
    c.portal.call(scenario)


@pytest.mark.parametrize('worker', [False, True])
def test_cancellation_during_explicit_iterator_close_is_preserved(scope, monkeypatch, worker):
    c, user, conversation = scope

    async def scenario():
        async with groq_transport(monkeypatch, user, conversation, slow_close=True) as h:
            stream = timed(h.deltas(True)) if worker else h.deltas()
            assert await anext(stream) == 'partial'
            task = asyncio.create_task(stream.aclose())
            try:
                await asyncio.wait_for(h.closing.wait(), 1)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
                h.release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert h.closed and h.close_attempts == 1
            finally:
                h.release.set()
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    c.portal.call(scenario)


def timed(stream,deadline=1):
    return generation_worker._stream_with_generation_timeouts(stream,deadline=asyncio.get_running_loop().time()+deadline,
        usage_state=chat_providers.ProviderUsageState(),cancel_status=lambda:GenerationRunStatus.STOPPED)


def test_worker_iterator_close_drains_nested_groq_iterator(scope,monkeypatch):
    c,user,conversation=scope
    async def scenario():
        async with groq_transport(monkeypatch,user,conversation) as h:
            stream=timed(h.deltas(True));assert await anext(stream)=='partial';await stream.aclose();assert h.closed
    c.portal.call(scenario)


@pytest.mark.parametrize(('phase','code'),[('first','AI_FIRST_CHUNK_TIMEOUT'),('idle','AI_STREAM_IDLE_TIMEOUT'),('total','AI_GENERATION_TIMEOUT')])
def test_timeout_finishes_response_close_before_returning(scope,monkeypatch,phase,code):
    c,user,conversation=scope
    monkeypatch.setattr(generation_worker,'GENERATION_FIRST_CHUNK_TIMEOUT_SECONDS',.01 if phase=='first' else 1)
    monkeypatch.setattr(generation_worker,'GENERATION_IDLE_TIMEOUT_SECONDS',.01)
    async def scenario():
        async with groq_transport(monkeypatch,user,conversation,mode='blocked' if phase=='idle' else 'before-first',slow_close=True) as h:
            async def consume():
                async for _ in timed(h.deltas(True),.01 if phase=='total' else 1):pass
            task=asyncio.create_task(consume())
            try:
                await asyncio.wait_for(h.closing.wait(),1);await asyncio.sleep(0)
                assert not task.done(), 'Timeout detached response cleanup'
                h.release.set()
                with pytest.raises(AppError) as error:await task
                assert error.value.code==code and h.closed
            finally:
                h.release.set();task.cancel()
                with suppress(asyncio.CancelledError,AppError):await task
    c.portal.call(scenario)


def test_stop_retains_generation_slot_until_response_close(scope,monkeypatch):
    c,user,conversation=scope
    monkeypatch.setattr(generation_tasks,'settings',replace(settings,max_active_generations_per_user=1,max_active_generations=2))
    async def scenario():
        async with groq_transport(monkeypatch,user,conversation,slow_close=True) as h:
            manager=generation_tasks.GenerationTaskManager()
            async def worker(publish,status):
                async for _ in timed(h.deltas(True)):pass
            with manager.admit(user) as slot:queue=manager.start('local-run',worker,admission=slot)
            worker_task=manager._active['local-run'].task;stopping=None
            try:
                await h.waiting.wait();stopping=asyncio.create_task(manager.cancel('local-run',GenerationRunStatus.STOPPED))
                await asyncio.wait_for(h.closing.wait(),1);await asyncio.sleep(0)
                assert manager.has_task('local-run')
                with pytest.raises(AppError):
                    with manager.admit(user):pass
                h.release.set();await stopping
                with suppress(asyncio.CancelledError):await worker_task
                await asyncio.sleep(0);assert h.closed
                with manager.admit(user):pass
            finally:
                h.release.set()
                if stopping:await stopping
                await manager.shutdown();manager.unsubscribe('local-run',queue)
    c.portal.call(scenario)


def test_disconnect_and_reconnect_keep_the_same_groq_response(scope, monkeypatch):
    c, user, conversation = scope

    async def scenario():
        async with groq_transport(monkeypatch, user, conversation) as h:
            manager = generation_tasks.GenerationTaskManager()

            async def worker(publish, status):
                async with aclosing(timed(h.deltas(True))) as stream:
                    async for delta in stream:
                        publish(generation_tasks._event('delta', content=delta))

            with manager.admit(user) as slot:
                queue = manager.start('reconnect-run', worker, admission=slot)
            try:
                await asyncio.wait_for(h.waiting.wait(), 1)
                manager.unsubscribe('reconnect-run', queue)
                await asyncio.sleep(0)
                assert manager.has_task('reconnect-run') and not h.closed
                assert h.close_attempts == 0
                queue = manager.subscribe('reconnect-run')
                assert queue in manager._active['reconnect-run'].subscribers
                snapshot = manager.snapshot('reconnect-run')
                assert snapshot['content'] == 'partial'
                assert h.requests == 1
                await manager.cancel('reconnect-run', GenerationRunStatus.STOPPED)
                assert h.closed
            finally:
                await manager.shutdown()
                manager.unsubscribe('reconnect-run', queue)
    c.portal.call(scenario)


def test_cancellation_during_sdk_eof_close_releases_body(scope, monkeypatch):
    c, user, conversation = scope

    async def scenario():
        async with groq_transport(monkeypatch, user, conversation, mode='success', slow_close=True) as h:
            async def consume():
                async for _ in h.deltas():
                    pass

            task = asyncio.create_task(consume())
            try:
                await asyncio.wait_for(h.closing.wait(), 1)
                task.cancel()
                await asyncio.sleep(0)
                h.release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert h.closed, 'HTTPX marked response closed before body cleanup completed'
                assert h.close_attempts == 1
            finally:
                h.release.set()
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    c.portal.call(scenario)


def test_real_sdk_cancel_keeps_full_unknown_budget_reserve(scope,monkeypatch):
    c,user,conversation=scope
    prices={'groq':{'openai/gpt-oss-120b':{'input_per_million_usd':'1','output_per_million_usd':'1'}}}
    monkeypatch.setattr(paid_calls,'settings',replace(settings,ai_user_daily_budget_usd='1',ai_app_daily_budget_usd='2',max_input_tokens=100,ai_pricing_json=json.dumps(prices)))
    monkeypatch.setattr(chat_providers,'settings',replace(settings,max_output_tokens=100))
    async def scenario():
        async with groq_transport(monkeypatch,user,conversation) as h:
            stream=h.deltas();assert await anext(stream)=='partial';await stream.aclose();assert h.closed
    c.portal.call(scenario)
    with engine.connect() as db:
        assert db.execute(text('SELECT state,reserved_units,actual_units FROM ai_budget_reservations WHERE user_id=:id'),{'id':user}).one()==('unknown',20000,None)


@pytest.mark.parametrize('compact', [False, True])
def test_worker_chunk_processing_error_awaits_response_close(authenticated_client, monkeypatch, compact):
    ids = _seed_generation(authenticated_client)
    spec = replace(_spec(ids), ai_messages=[{'role': 'user', 'content': 'earlier'}, {'role': 'user', 'content': 'current'}])
    monkeypatch.setattr(generation_worker, 'GENERATION_MAX_BUFFER_CHARS', 1)

    async def scenario():
        async with groq_transport(monkeypatch, ids['user_id'], ids['conversation_id'], slow_close=True, reject_first=compact) as h:
            events = []
            terminal_observations = []
            finalize = generation_worker._finalize_generation_with_retries

            async def observed_finalize(**kwargs):
                terminal_observations.append(h.closed)
                return await finalize(**kwargs)

            monkeypatch.setattr(generation_worker, '_finalize_generation_with_retries', observed_finalize)
            task = asyncio.create_task(generation_worker._execute_chat_generation(
                spec, lambda event: events.append(json.loads(event)), lambda: GenerationRunStatus.INTERRUPTED))
            try:
                await asyncio.wait_for(h.closing.wait(), 1)
                await asyncio.sleep(0)
                assert not task.done(), 'Chunk processing error abandoned response cleanup'
                h.release.set()
                await task
                assert h.closed and h.close_attempts == 1
                assert h.requests == (2 if compact else 1)
                assert events[-1]['code'] == 'AI_RESPONSE_TOO_LARGE'
                assert terminal_observations == [True], 'Terminal persistence started before response cleanup'
            finally:
                h.release.set()
                await task
    authenticated_client.portal.call(scenario)
