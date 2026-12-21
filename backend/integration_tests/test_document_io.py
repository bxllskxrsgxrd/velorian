"""Actual PostgreSQL/S3 boundaries, with isolated schema/bucket from conftest."""
import asyncio
from dataclasses import replace
from uuid import uuid4
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError


def test_file_statement_deadline_is_local_and_rollback_preserves_database(client, monkeypatch):
    from app.core import database
    from app.core.database import SessionLocal, file_transaction_limits
    monkeypatch.setattr(database, 'settings', replace(database.settings, file_database_statement_timeout_ms=10))
    with SessionLocal() as db:
        baseline = db.scalar(text('SHOW statement_timeout'))
        db.rollback()
        file_transaction_limits(db)
        with pytest.raises(DBAPIError) as error:
            db.execute(text('SELECT pg_sleep(1)'))
        assert error.value.orig.sqlstate == '57014'
        db.rollback()
        assert db.scalar(text('SHOW statement_timeout')) == baseline
        assert db.scalar(text('SELECT 1')) == 1
    assert database.engine.pool.timeout() == database.settings.database_pool_timeout_seconds


def test_file_lock_deadline_and_other_transaction_survives(client, monkeypatch):
    from app.core import database
    from app.core.database import SessionLocal, file_transaction_limits
    monkeypatch.setattr(database, 'settings', replace(database.settings, file_database_lock_timeout_ms=10))
    with database.engine.begin() as conn:
        conn.execute(text('CREATE TABLE pr3_lock (id INTEGER PRIMARY KEY, value INTEGER)'))
        conn.execute(text('INSERT INTO pr3_lock VALUES (1, 0)'))
    try:
        with SessionLocal() as holder, SessionLocal() as waiter:
            holder.execute(text('UPDATE pr3_lock SET value = 1 WHERE id = 1'))
            file_transaction_limits(waiter)
            with pytest.raises(DBAPIError) as error:
                waiter.execute(text('UPDATE pr3_lock SET value = 2 WHERE id = 1'))
            assert error.value.orig.sqlstate == '55P03'
            waiter.rollback()
            holder.commit()
            assert waiter.scalar(text('SELECT value FROM pr3_lock WHERE id = 1')) == 1
    finally:
        with database.engine.begin() as conn: conn.execute(text('DROP TABLE pr3_lock'))


def test_real_s3_limits_and_roundtrip(client, monkeypatch):
    from app.documents import storage
    instance = storage.get_file_storage()
    key = 'pr3/' + uuid4().hex
    async def scenario():
        try:
            await instance.save(key, b'file body', 'text/plain')
            assert await instance.get(key) == b'file body'
            monkeypatch.setattr(storage, 'settings', replace(storage.settings, s3_max_object_bytes=3))
            from app.core.errors import AppError
            with pytest.raises(AppError) as error: await instance.get(key)
            assert error.value.code == 'STORAGE_OBJECT_TOO_LARGE'
        finally:
            await instance.delete(key)
    asyncio.run(scenario())


def test_unavailable_s3_has_bounded_attempts(client, monkeypatch):
    from app.documents import storage
    from app.core.errors import AppError
    monkeypatch.setattr(storage, 'settings', replace(storage.settings,
        s3_endpoint='http://127.0.0.1:1', s3_connect_timeout_seconds=0.1,
        s3_read_timeout_seconds=0.1, s3_total_max_attempts=1))
    instance = storage.S3FileStorage()
    try:
        with pytest.raises(AppError) as error: asyncio.run(instance.get('unavailable'))
        assert error.value.code == 'FILE_STORAGE_UNAVAILABLE'
        assert instance.client.meta.config.retries['total_max_attempts'] == 1
    finally:
        instance.client.close()


@pytest.mark.parametrize('mode', ['slow-body', 'unavailable-service'])
def test_real_s3_slow_read_and_retry_budget(client, monkeypatch, mode):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread
    from app.documents import storage
    from app.core.errors import AppError
    release = Event()
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            requests.append(self.path)
            if mode == 'unavailable-service':
                self.send_response(503); self.send_header('Content-Length', '0'); self.end_headers()
            else:
                self.send_response(200); self.send_header('Content-Length', '5'); self.end_headers()
                release.wait()
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True); thread.start()
    monkeypatch.setattr(storage, 'settings', replace(storage.settings,
        s3_endpoint=f'http://127.0.0.1:{server.server_port}', s3_connect_timeout_seconds=0.1,
        s3_read_timeout_seconds=0.1, s3_total_max_attempts=2))
    instance = storage.S3FileStorage()
    try:
        with pytest.raises(AppError) as error: asyncio.run(instance.get('slow'))
        assert error.value.code == 'FILE_STORAGE_UNAVAILABLE'
        assert len(requests) == (2 if mode == 'unavailable-service' else 1)
    finally:
        release.set(); instance.client.close(); server.shutdown(); server.server_close(); thread.join()
