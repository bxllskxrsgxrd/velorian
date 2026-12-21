import asyncio
import io
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
import pytest
from sqlalchemy import create_engine, text
from app.core.config import settings
from app.core.errors import AppError
from app.documents import storage


def test_s3_uses_bounded_sdk_timeouts_and_attempts(monkeypatch):
    monkeypatch.setattr(storage, 'settings', replace(settings, s3_access_key='test', s3_secret_key='test',
        s3_endpoint='http://127.0.0.1:1', s3_connect_timeout_seconds=1, s3_read_timeout_seconds=2, s3_total_max_attempts=2))
    client = storage.S3FileStorage().client
    assert client.meta.config.connect_timeout == 1
    assert client.meta.config.read_timeout == 2
    assert client.meta.config.retries['total_max_attempts'] == 2
    client.close()


def test_s3_read_is_bounded_and_body_closed(monkeypatch):
    monkeypatch.setattr(storage, 'settings', replace(settings, s3_max_object_bytes=3))
    body = io.BytesIO(b'toolarge')
    instance = object.__new__(storage.S3FileStorage)
    instance.bucket = 'test'
    instance.client = SimpleNamespace(get_object=lambda **kwargs: {'Body': body, 'ContentLength': 8})
    with pytest.raises(AppError): asyncio.run(instance.get('key'))
    assert body.closed


def test_s3_cancellation_waits_for_real_io_completion():
    started, release = Event(), Event()
    instance = object.__new__(storage.S3FileStorage)
    instance.bucket = 'test'
    def put(**kwargs):
        started.set(); release.wait()
    instance.client = SimpleNamespace(put_object=put)
    async def scenario():
        task = asyncio.create_task(instance.save('key', b'x', 'text/plain'))
        await asyncio.to_thread(started.wait)
        task.cancel()
        await asyncio.sleep(0)
        try:
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError): await task
    asyncio.run(scenario())


def test_file_db_timeouts_are_transaction_local_and_noop_on_sqlite():
    from app.core.database import file_transaction_limits
    from sqlalchemy.orm import Session
    engine = create_engine('sqlite://')
    with Session(engine) as db:
        file_transaction_limits(db)
        assert db.scalar(text('SELECT 1')) == 1
    engine.dispose()
