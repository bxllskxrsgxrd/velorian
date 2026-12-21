import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4
import pytest
from sqlalchemy import text
from app.core.config import settings
from app.core.errors import AppError
from app.core.database import engine


@pytest.fixture(autouse=True)
def isolated_budget_rows():
    from app.core.database import init_database
    init_database()
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM ai_budget_reservations'))
        conn.execute(text('DELETE FROM ai_budget_days'))
    yield
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM ai_budget_reservations'))
        conn.execute(text('DELETE FROM ai_budget_days'))


def controls(monkeypatch, **kwargs):
    from app.providers import paid_calls
    prices = json.dumps({'groq': {'mock': {'input_per_million_usd': '1', 'output_per_million_usd': '1'}}})
    configured = replace(settings, ai_user_daily_budget_usd='0.0003', ai_app_daily_budget_usd='0.0006',
        max_input_tokens=100, ai_pricing_json=prices, **kwargs)
    monkeypatch.setattr(paid_calls, 'settings', configured)
    return paid_calls


def test_production_requires_explicit_valid_budgets():
    with pytest.raises(RuntimeError):
        replace(settings, app_env='production').validate_ai_controls()
    for value in ('', 'bad', '-1', 'NaN', 'Infinity', '0'):
        with pytest.raises(RuntimeError):
            replace(settings, app_env='production', ai_user_daily_budget_usd=value,
                ai_app_daily_budget_usd='1').validate_ai_controls()


@pytest.mark.parametrize('outcome', ['unknown', 'error', 'timeout'])
def test_paid_call_ambiguous_result_holds_reserve(monkeypatch, outcome):
    paid = controls(monkeypatch)
    user = uuid4().hex
    async def provider(**kwargs):
        if outcome == 'error': raise OSError('uncertain send')
        if outcome == 'timeout': raise TimeoutError('uncertain send')
        return SimpleNamespace(usage=None)
    async def scenario():
        try:
            await paid.completion(provider, {'model': 'mock', 'max_completion_tokens': 100},
                user_id=user, correlation_id='request', purpose='memory', event_id=uuid4().hex)
        except (OSError, TimeoutError): pass
        with pytest.raises(AppError) as denied:
            await paid.completion(provider, {'model': 'mock', 'max_completion_tokens': 100},
                user_id=user, correlation_id='new', purpose='title', event_id=uuid4().hex)
        assert denied.value.code == 'AI_USER_BUDGET_EXHAUSTED'
    asyncio.run(scenario())


def test_repeat_request_and_independent_retry_have_distinct_admission(monkeypatch):
    paid = controls(monkeypatch)
    user = uuid4().hex
    async def provider(**kwargs):
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5))
    async def scenario():
        options = {'model': 'mock', 'max_completion_tokens': 100}
        await paid.completion(provider, options, user_id=user, correlation_id='same', purpose='summary', event_id=uuid4().hex)
        with pytest.raises(AppError) as duplicate:
            await paid.completion(provider, options, user_id=user, correlation_id='same', purpose='summary', event_id=uuid4().hex)
        assert duplicate.value.code == 'AI_ATTEMPT_ALREADY_CLAIMED'
        await paid.completion(provider, options, user_id=user, correlation_id='same', purpose='summary', attempt='retry-1', event_id=uuid4().hex)
    asyncio.run(scenario())
    with engine.connect() as conn:
        assert conn.scalar(text('SELECT count(*) FROM ai_budget_reservations WHERE user_id = :user'), {'user': user}) == 2
        assert conn.scalar(text('SELECT sum(actual_units) FROM ai_budget_reservations WHERE user_id = :user'), {'user': user}) == 2000


@pytest.mark.parametrize('purpose', ['chat', 'title', 'summary', 'memory', 'vision', 'file_generation'])
def test_emergency_switch_prevents_every_paid_purpose(monkeypatch, purpose):
    paid = controls(monkeypatch, ai_paid_calls_enabled=False)
    async def forbidden(**kwargs):
        pytest.fail('A disabled AI call reached the provider')
    with pytest.raises(AppError) as denied:
        asyncio.run(paid.completion(forbidden, {'model': 'mock'}, user_id=uuid4().hex,
            correlation_id='disabled', purpose=purpose, event_id=uuid4().hex))
    assert denied.value.code == 'AI_PAID_CALLS_DISABLED'


def test_unknown_pricing_is_rejected_before_provider(monkeypatch):
    paid = controls(monkeypatch)
    async def forbidden(**kwargs): pytest.fail('Unpriced provider was called')
    with pytest.raises(AppError) as denied:
        asyncio.run(paid.completion(forbidden, {'model': 'unpriced'}, user_id=uuid4().hex,
            correlation_id='no-price', purpose='vision', event_id=uuid4().hex))
    assert denied.value.code == 'AI_PRICING_UNAVAILABLE'


def test_generation_admission_limits_preparation_and_frees_after_cancel(monkeypatch):
    from app.generation import generation_tasks
    monkeypatch.setattr(generation_tasks, 'settings', replace(settings,
        max_active_generations_per_user=1, max_active_generations=2))
    manager = generation_tasks.GenerationTaskManager()
    async def scenario():
        async def worker(publish, status): await asyncio.Event().wait()
        with manager.admit('alice') as slot:
            with pytest.raises(AppError):
                with manager.admit('alice'): pass
            manager.start('run-a', worker, admission=slot)
        with manager.admit('bob'):
            with pytest.raises(AppError):
                with manager.admit('carol'): pass
        assert await manager.cancel('run-a', generation_tasks.GenerationRunStatus.STOPPED)
        with manager.admit('alice'): pass
        await manager.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize('bad_rate', ['NaN', 'Infinity', '-1', 'garbage', '0'])
def test_invalid_or_zero_pricing_cannot_open_paid_access(monkeypatch, bad_rate):
    paid = controls(monkeypatch)
    monkeypatch.setattr(paid, 'settings', replace(paid.settings, ai_pricing_json=json.dumps({
        'groq': {'mock': {'input_per_million_usd': bad_rate, 'output_per_million_usd': bad_rate}}})))
    async def forbidden(**kwargs): pytest.fail('Invalid pricing reached provider')
    with pytest.raises(AppError) as denied:
        asyncio.run(paid.completion(forbidden, {'model': 'mock', 'max_completion_tokens': 100},
            user_id=uuid4().hex, correlation_id='bad-price', purpose='chat', event_id=uuid4().hex))
    assert denied.value.code == 'AI_PRICING_UNAVAILABLE'


@pytest.mark.parametrize("enabled", [True, False])
def test_real_auxiliary_entrypoints_share_durable_budget(monkeypatch, authenticated_client, enabled):
    paid = controls(monkeypatch)
    monkeypatch.setattr(paid, 'settings', replace(paid.settings,
        ai_user_daily_budget_usd='1', ai_app_daily_budget_usd='2', max_input_tokens=100000, ai_paid_calls_enabled=enabled))
    from app.providers import chat_providers
    from app.generation import generation_routes, generation_worker
    from app.chat import branch_summaries, chat_attachments
    from app.documents.file_processing import ExtractedFile
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    async def create(**kwargs):
        assert enabled, 'Disabled auxiliary operation reached provider'
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{}'), finish_reason='stop')],
            usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(chat_providers, 'client', client)
    for module in (generation_routes, generation_worker, branch_summaries, chat_attachments):
        monkeypatch.setattr(module, 'settings', replace(settings, groq_model='mock', groq_vision_model='mock'))
    monkeypatch.setattr(chat_attachments, 'extract_text', lambda *args: ExtractedFile('local', 'ready'))
    monkeypatch.setattr(chat_attachments, 'image_to_data_url', lambda content: 'data:image/png;base64,abc')
    async def scenario():
        await generation_routes._generate_chat_title('Hello', 'fallback', user_id=user, correlation_id='aux-title')
        await generation_worker._extract_memory_patch('Prefer concise responses', user_id=user, correlation_id='aux-memory')
        await branch_summaries._generate_branch_summary(client, None,
            [SimpleNamespace(id='m', role='user', content='Discuss general architecture')], user_id=user, correlation_id='aux-summary')
        await chat_attachments._extract_file('test.png', 'image/png', b'fake', client=client,
            user_id=user, correlation_id='aux-vision')
        from app.core.observability import drain_observability_writes
        await drain_observability_writes()
    asyncio.run(scenario())
    with engine.connect() as conn:
        assert conn.scalar(text('SELECT count(*) FROM ai_budget_reservations WHERE user_id = :user'), {'user': user}) == (4 if enabled else 0)
        assert conn.scalar(text('SELECT sum(actual_units) FROM ai_budget_reservations WHERE user_id = :user'), {'user': user}) == (4000 if enabled else None)
        assert conn.scalar(text('SELECT count(*) FROM ai_usage_events WHERE user_id = :user'), {'user': user}) == (4 if enabled else 0)


def test_real_streams_settle_usage_and_count_gemini_thought_tokens(monkeypatch, authenticated_client):
    paid = controls(monkeypatch)
    from app.providers import chat_providers as providers
    prices = json.loads(paid.settings.ai_pricing_json)
    prices['gemini'] = prices['groq']
    monkeypatch.setattr(paid, 'settings', replace(paid.settings, ai_pricing_json=json.dumps(prices),
        ai_user_daily_budget_usd='1', ai_app_daily_budget_usd='2'))
    monkeypatch.setattr(providers, 'settings', replace(settings, max_output_tokens=100))
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    async def groq_create(**kwargs):
        async def chunks():
            yield SimpleNamespace(usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5),
                choices=[SimpleNamespace(delta=SimpleNamespace(content='groq'), finish_reason='stop')])
        return chunks()
    async def gemini_create(**kwargs):
        async def chunks():
            yield SimpleNamespace(text='gemini', candidates=[], usage_metadata=SimpleNamespace(
                prompt_token_count=5, candidates_token_count=5, thoughts_token_count=7))
        return chunks()
    clients = providers.ChatProviders(
        groq=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=groq_create))),
        gemini=SimpleNamespace(models=SimpleNamespace(generate_content_stream=gemini_create)), timeout=1)
    async def scenario():
        for provider in ('groq', 'gemini'):
            model = providers.ChatModelSpec('mock', 'mock', 'mock', provider, 'mock')
            parts = [part async for part in providers._stream_ai_deltas([{'role': 'user', 'content': 'test'}],
                user, None, False, model, providers=clients, task_type='chat', prompt_version='test',
                correlation_id='stream-' + provider)]
            assert parts == [provider]
    asyncio.run(scenario())
    with engine.connect() as conn:
        assert conn.scalar(text('SELECT sum(actual_units) FROM ai_budget_reservations WHERE user_id = :user'), {'user': user}) == 2700


def test_http_generation_admission_replay_and_emergency_read_access(monkeypatch, authenticated_client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.providers import chat_providers
    from app.generation import generation_tasks, generation_routes
    paid = controls(monkeypatch)
    monkeypatch.setattr(paid, 'settings', replace(paid.settings, ai_user_daily_budget_usd='1', ai_app_daily_budget_usd='2'))
    monkeypatch.setattr(chat_providers, 'settings', replace(settings, groq_model='mock', max_output_tokens=100))
    monkeypatch.setattr(generation_routes, 'settings', paid.settings)
    monkeypatch.setattr(generation_tasks, 'settings', replace(settings, max_active_generations_per_user=1, max_active_generations=2))
    started, release = Event(), Event()
    async def create(**kwargs):
        async def chunks():
            started.set()
            await asyncio.to_thread(release.wait, 5)
            yield SimpleNamespace(usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5),
                choices=[SimpleNamespace(delta=SimpleNamespace(content='answer'), finish_reason='stop')])
        return chunks()
    monkeypatch.setattr(chat_providers, 'client', SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    client = authenticated_client
    conversations = [client.post('/api/conversations', json={'title': 'Admission'}).json()['conversation']['id'] for _ in range(2)]
    user = client.get('/api/auth/me').json()['user']['id']
    def send():
        return client.post(f'/api/conversations/{conversations[0]}/stream', data={'prompt': 'Hello'}, headers={'X-Request-ID': 'http-admission'})
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(send)
        try:
            assert started.wait(5)
            denied = client.post(f'/api/conversations/{conversations[1]}/stream', data={'prompt': 'Hello'})
            assert denied.status_code == 429
            assert denied.json()['error']['code'] == 'AI_USER_GENERATION_LIMIT'
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 200
    assert send().status_code == 200  # Replay is a subscription/snapshot, never another paid attempt.
    monkeypatch.setattr(paid, 'settings', replace(paid.settings, ai_paid_calls_enabled=False))
    assert client.get('/api/conversations').status_code == 200
    response = client.post(f'/api/conversations/{conversations[1]}/stream', data={'prompt': 'Hello'})
    assert 'AI_PAID_CALLS_DISABLED' in response.text
    with engine.connect() as conn:
        assert conn.scalar(text('SELECT count(*) FROM ai_budget_reservations WHERE user_id = :user'), {'user': user}) == 1


def test_cancelled_stream_never_releases_partial_usage_reserve(monkeypatch, authenticated_client):
    paid = controls(monkeypatch)
    from app.providers import chat_providers as providers
    monkeypatch.setattr(paid, 'settings', replace(paid.settings, ai_user_daily_budget_usd='1', ai_app_daily_budget_usd='2'))
    monkeypatch.setattr(providers, 'settings', replace(settings, max_output_tokens=100))
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    async def create(**kwargs):
        async def chunks():
            yield SimpleNamespace(usage=SimpleNamespace(prompt_tokens=5, completion_tokens=1),
                choices=[SimpleNamespace(delta=SimpleNamespace(content='partial'), finish_reason=None)])
            await asyncio.Event().wait()
        return chunks()
    clients = providers.ChatProviders(SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), None, 1)
    async def scenario():
        stream = providers._stream_groq_deltas([{'role': 'user', 'content': 'test'}], user, None,
            False, providers.ChatModelSpec('mock', 'mock', 'mock', 'groq', 'mock'), providers=clients,
            task_type='chat', prompt_version='test', correlation_id='cancelled')
        assert await anext(stream) == 'partial'
        await stream.aclose()
    asyncio.run(scenario())
    with engine.connect() as conn:
        assert conn.execute(text('SELECT state, reserved_units, actual_units FROM ai_budget_reservations WHERE user_id = :user'), {'user': user}).one() == ('unknown', 20000, None)


@pytest.mark.parametrize('outcome', ['success', 'error', 'timeout', 'cancel-before-start'])
def test_generation_slot_release_for_terminal_outcomes(monkeypatch, outcome):
    from app.generation import generation_tasks
    monkeypatch.setattr(generation_tasks, 'settings', replace(settings,
        max_active_generations_per_user=1, max_active_generations=1))
    manager = generation_tasks.GenerationTaskManager()
    async def scenario():
        async def worker(publish, status):
            if outcome == 'error': raise OSError('synthetic')
            if outcome == 'timeout': raise TimeoutError('synthetic')
        with manager.admit('alice') as slot:
            manager.start('run', worker, admission=slot)
        task = manager._active['run'].task
        if outcome == 'cancel-before-start': task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        with manager.admit('alice'): pass
        await manager.shutdown()
    asyncio.run(scenario())


def test_replayed_attempt_cannot_be_resent_after_model_configuration_change(monkeypatch):
    paid = controls(monkeypatch)
    pricing = json.loads(paid.settings.ai_pricing_json)
    pricing['groq']['other-model'] = pricing['groq']['mock']
    monkeypatch.setattr(paid, 'settings', replace(paid.settings, ai_pricing_json=json.dumps(pricing),
        ai_user_daily_budget_usd='1', ai_app_daily_budget_usd='2'))
    async def create(**kwargs): return SimpleNamespace(usage=None)
    user = uuid4().hex
    async def scenario():
        for model in ('mock', 'other-model'):
            if model == 'mock':
                await paid.completion(create, {'model': model, 'messages': [{'role': 'user', 'content': 'same operation'}]},
                    user_id=user, correlation_id='restarted-request', purpose='title', event_id=uuid4().hex)
            else:
                with pytest.raises(AppError) as duplicate:
                    await paid.completion(create, {'model': model, 'messages': [{'role': 'user', 'content': 'same operation'}]},
                        user_id=user, correlation_id='restarted-request', purpose='title', event_id=uuid4().hex)
                assert duplicate.value.code == 'AI_ATTEMPT_ALREADY_CLAIMED'
    asyncio.run(scenario())
