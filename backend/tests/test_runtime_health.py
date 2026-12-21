import json
import logging
from dataclasses import replace

from app.core.config import settings


def test_readiness_allows_saved_data_without_ai(client, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main.chat_providers, 'client', None)
    monkeypatch.setattr(main.chat_providers, 'gemini_client', None)
    result = client.get('/health/ready')
    assert result.status_code == 200
    assert result.json() == {'status': 'ready'}


def test_unknown_routes_and_request_ids_do_not_enter_diagnostics(client, caplog):
    marker = 'private-content-in-untrusted-header'
    response = client.get('/unknown-' + marker + '?token=' + marker, headers={'X-Request-ID': marker})
    assert response.status_code == 404
    assert marker not in caplog.text
    assert marker not in client.get('/metrics').text
    assert response.headers['x-request-id'] == marker  # Idempotency contract stays intact.


def test_production_formatter_omits_exception_contents():
    from app.core import observability
    formatter_type = getattr(observability, 'SafeProductionFormatter', None)
    assert formatter_type is not None, 'Production logs need a formatter without raw exceptions'
    record = logging.LogRecord('sqlalchemy.engine', logging.ERROR, '', 0,
        'password=secret; INSERT chat content', (), None)
    result = json.loads(formatter_type().format(record))
    assert result == {'event': 'RUNTIME_LOG', 'logger': 'sqlalchemy.engine', 'level': 'ERROR'}


def test_diagnostic_correlation_is_stable_across_http_and_worker_logs():
    from app.core.observability import diagnostic_id
    once = diagnostic_id('arbitrary-client-id')
    assert diagnostic_id(once) == once


def test_readiness_fails_when_storage_unavailable_but_liveness_survives(client, monkeypatch):
    from app.core import health
    def unavailable(): raise OSError('synthetic unavailable storage')
    monkeypatch.setattr(health, '_storage_probe', unavailable)
    response = client.get('/health/ready')
    assert response.status_code == 503
    assert response.json() == {'status': 'not_ready'}
    assert client.get('/health/live').json() == {'status': 'ok'}
    assert 'synthetic' not in response.text


def test_readiness_timeout_does_not_queue_more_probes(monkeypatch):
    import asyncio
    import threading
    from app.core import health
    started, release = threading.Event(), threading.Event()
    count = []
    def blocking():
        count.append(1)
        started.set()
        release.wait(5)
    monkeypatch.setattr(health, '_database_snapshot', blocking)
    monkeypatch.setattr(health, '_storage_probe', lambda: None)
    async def scenario():
        monkeypatch.setattr(health, '_probe_task', None)
        first = asyncio.create_task(health.ready(True))
        await asyncio.to_thread(started.wait, 1)
        second = asyncio.create_task(health.ready(True))
        try:
            assert await first is False
            assert await second is False
            assert len(count) == 1
        finally:
            release.set()
            await health._probe_task
    asyncio.run(scenario())


def test_readiness_refuses_uninitialized_app():
    import asyncio
    from app.core import health
    assert asyncio.run(health.ready(False)) is False
