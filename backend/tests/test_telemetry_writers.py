"""Deterministic bounded delivery and isolated storage; no deployment resources."""
import asyncio
import json
import logging
import threading
import time
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core import observability
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.models import ActivityEvent


def writers():
    from app.core import telemetry_writer
    return telemetry_writer


def test_bounded_writer_exists():
    assert hasattr(observability, "shutdown_observability_writers"), "LOG.1.2 needs bounded lifecycle-managed delivery"


@pytest.mark.parametrize("sink", ["sql", "jsonl"])
def test_queue_rejects_without_spawning_tasks_or_blocking_loop(sink):
    w = writers()
    from prometheus_client import CollectorRegistry
    from app.core.telemetry_metrics import WriterMetrics
    metrics = WriterMetrics(CollectorRegistry())
    entered, release = threading.Event(), threading.Event()
    batches = []
    def consume(batch):
        entered.set()
        release.wait(2)
        batches.append(batch)
        return len(batch)
    writer = w.BoundedWriter(sink, capacity=2, batch_size=1, flush_interval=.01, consume=consume, metrics=metrics)
    async def scenario():
        baseline = len(asyncio.all_tasks())
        writer.start()
        assert writer.submit("first")
        assert await asyncio.to_thread(entered.wait, 1)
        assert writer.submit("second") and writer.submit("third")
        for _ in range(1000):
            assert not writer.submit("overflow")
        assert len(asyncio.all_tasks()) == baseline
        assert writer.depth == 2
        release.set()
        assert await writer.flush(1)
        assert await writer.shutdown(1)
        assert not writer.alive and not writer.submit("closed")
    try:
        asyncio.run(scenario())
    finally:
        release.set()
        writer.stop()
        writer.thread.join(2)
    assert batches == [["first"], ["second"], ["third"]]
    assert metrics.accepted.labels(sink)._value.get() == 3
    assert metrics.written.labels(sink)._value.get() == 3
    assert metrics.dropped.labels(sink, "overflow")._value.get() == 1000
    assert metrics.dropped.labels(sink, "closed")._value.get() == 1
    assert metrics.depth.labels(sink)._value.get() == 0


def test_batch_flushes_on_size_interval_and_shutdown():
    w = writers()
    batches = []
    written = threading.Event()
    def consume(batch):
        batches.append(list(batch))
        written.set()
        return len(batch)
    writer = w.BoundedWriter("sql", capacity=8, batch_size=3, flush_interval=.03, consume=consume)
    writer.start()
    async def scenario():
        for n in range(3):
            assert writer.submit(str(n))
        assert await asyncio.to_thread(written.wait, 1)
        assert batches[0] == ["0", "1", "2"]
        written.clear()
        assert writer.submit("interval")
        assert await asyncio.to_thread(written.wait, 1)
        assert batches[1] == ["interval"]
        assert writer.submit("shutdown")
        assert await writer.shutdown(1)
    asyncio.run(scenario())
    assert batches[-1] == ["shutdown"] and not writer.alive


def test_shutdown_timeout_does_not_close_in_use_resource_or_claim_completion():
    w = writers()
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    def consume(batch):
        entered.set()
        release.wait(2)
        assert not closed.is_set()
        return len(batch)
    writer = w.BoundedWriter("jsonl", capacity=2, batch_size=1, flush_interval=.01, consume=consume, close=closed.set)
    writer.start()
    async def scenario():
        assert writer.submit("active")
        assert await asyncio.to_thread(entered.wait, 1)
        assert writer.submit("pending")
        started = time.monotonic()
        assert not await writer.shutdown(.02)
        assert time.monotonic() - started < .5
        assert writer.alive and not closed.is_set() and writer.depth == 0
        assert not writer.submit("closed")
    try:
        asyncio.run(scenario())
    finally:
        release.set()
        writer.thread.join(2)
    assert closed.is_set() and not writer.alive


def test_snapshot_is_validated_and_frozen_before_delayed_sql(authenticated_client, monkeypatch):
    from app.core.diagnostic_context import DiagnosticContext, diagnostic_scope
    original = observability._activity_batch
    captured = []
    def consume(batch):
        captured.extend(json.loads(item) for item in batch)
        return original(batch)
    monkeypatch.setattr(observability, "_activity_batch", consume)
    user = authenticated_client.get("/api/auth/me").json()["user"]["id"]
    with diagnostic_scope(DiagnosticContext.for_request()) as context:
        assert observability.record_activity_event(user_id=user, event_type="conversation.created", resource_type="conversation", resource_id=str(uuid4()))
    authenticated_client.portal.call(observability.drain_observability_writes)
    item = next(item for item in captured if item["row"]["event_type"] == "conversation.created")
    assert item["diagnostic"]["correlation_id"] == context.correlation_id
    assert item["diagnostic"]["request_id"] == context.request_id
    assert item["row"]["id"] == item["diagnostic"]["event_id"]
    with SessionLocal() as db:
        row = db.get(ActivityEvent, item["row"]["id"])
        assert row is not None and row.created_at.isoformat().startswith(item["diagnostic"]["created_at"][:19])


def test_batch_primary_ids_make_replay_idempotent_and_bad_fk_isolated(client):
    from app.core.activity_telemetry import activity_snapshot, persist_activity_batch
    from app.core.event_contracts import EventPolicy
    def snapshot(user=None):
        return activity_snapshot(user_id=user, event_type="conversation.created", resource_type="conversation",
                                 resource_id=str(uuid4()), policy=EventPolicy())
    good1, bad, good2 = snapshot(), snapshot(str(uuid4())), snapshot()
    assert persist_activity_batch([good1, bad, good2], SessionLocal) == 2
    assert persist_activity_batch([good1, good2], SessionLocal) == 0
    ids = [json.loads(item)["row"]["id"] for item in (good1, bad, good2)]
    with SessionLocal() as db:
        assert [db.get(ActivityEvent, item) is not None for item in ids] == [True, False, True]


@pytest.mark.parametrize("field,value", [("observability_sql_queue_capacity", 0), ("observability_jsonl_queue_capacity", -1),
    ("observability_sql_batch_size", 1025), ("observability_sql_flush_interval_seconds", float("nan")),
    ("observability_shutdown_timeout_seconds", float("inf"))])
def test_configuration_rejects_unsafe_limits(field, value):
    with pytest.raises(ValueError):
        replace(settings, **{field: value}).validate_observability()


def test_unknown_commit_is_not_replayed_but_primary_id_allows_safe_reconciliation(client):
    from app.core.activity_telemetry import activity_snapshot, persist_activity_batch
    from app.core.telemetry_writer import WriteFailure
    snapshot = activity_snapshot(user_id=None, event_type="conversation.created", resource_type="conversation")
    commits = []
    class Uncertain:
        def __init__(self): self.db = SessionLocal()
        def __enter__(self): return self
        def __exit__(self, *_): self.db.close()
        def __getattr__(self, key): return getattr(self.db, key)
        def commit(self):
            self.db.commit()
            commits.append(True)
            raise OSError("SYNTHETIC_PRIVATE_CONNECTION")
    with pytest.raises(WriteFailure, match="unknown_commit"):
        persist_activity_batch([snapshot], Uncertain)
    assert len(commits) == 1
    row_id = json.loads(snapshot)["row"]["id"]
    with SessionLocal() as db:
        assert db.get(ActivityEvent, row_id) is not None
    assert persist_activity_batch([snapshot], SessionLocal) == 0


def test_only_confirmed_transient_sql_errors_retry_with_bounded_backoff(client, monkeypatch):
    from app.core import activity_telemetry as activity
    from sqlalchemy.exc import OperationalError
    import sqlite3
    snapshot = activity.activity_snapshot(user_id=None, event_type="auth.login", resource_type="user")
    attempts, delays = [], []
    class Busy:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def get_bind(self): return SimpleBind
        def execute(self, *_):
            attempts.append(True)
            original = sqlite3.OperationalError("SYNTHETIC_PRIVATE")
            original.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise OperationalError("SYNTHETIC SQL", {}, original)
        def rollback(self): pass
    from types import SimpleNamespace
    SimpleBind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    monkeypatch.setattr(activity.time, "sleep", delays.append)
    with pytest.raises(writers().WriteFailure, match="write_error"):
        activity.persist_activity_batch([snapshot], Busy)
    assert len(attempts) == 3 and delays == [.025, .05]


def test_disk_full_and_partial_write_do_not_corrupt_following_jsonl(tmp_path, monkeypatch):
    from app.core.jsonl_telemetry import JsonlFile
    import app.core.jsonl_telemetry as jsonl
    file = JsonlFile(tmp_path / "synthetic.jsonl", 1048576, 2)
    file.write(['{"event":"first"}'])
    original = jsonl.os.write
    def partial(descriptor, data):
        original(descriptor, data[:5])
        raise OSError(28, "SYNTHETIC_PRIVATE_DISK_FULL")
    monkeypatch.setattr(jsonl.os, "write", partial)
    with pytest.raises(OSError, match="jsonl_write_failed"):
        file.write(['{"event":"lost"}'])
    monkeypatch.setattr(jsonl.os, "write", original)
    file.write(['{"event":"recovered"}'])
    file.close()
    assert [json.loads(line)["event"] for line in (tmp_path / "synthetic.jsonl").read_text().splitlines()] == ["first", "recovered"]


def test_concurrent_thread_producers_write_complete_json_lines_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from app.core.jsonl_telemetry import JsonlFile
    file = JsonlFile(tmp_path / "concurrent.jsonl", 1048576, 2)
    writer = writers().BoundedWriter("jsonl", capacity=128, batch_size=1, flush_interval=.01, consume=file.write, close=file.close)
    writer.start()
    def publish(n):
        return writer.submit(json.dumps({"id": n, "text": "синтетика"}))
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(publish, range(80)))
    assert asyncio.run(writer.shutdown(1))
    rows = [json.loads(line) for line in (tmp_path / "concurrent.jsonl").read_text().splitlines()]
    assert len(rows) == 80 and {row["id"] for row in rows} == set(range(80))


def test_metrics_faults_and_failed_sink_do_not_disable_other_writer():
    from prometheus_client import CollectorRegistry
    from app.core.telemetry_metrics import WriterMetrics
    w = writers()
    metrics = WriterMetrics(CollectorRegistry())
    saved = []
    def fail(_): raise OSError("SYNTHETIC_PRIVATE_DB")
    sql = w.BoundedWriter("sql", capacity=2, batch_size=1, flush_interval=.01, consume=fail, metrics=metrics)
    file = w.BoundedWriter("jsonl", capacity=2, batch_size=1, flush_interval=.01,
        consume=lambda batch: saved.extend(batch) or len(batch), metrics=metrics)
    sql.start(); file.start()
    async def scenario():
        assert sql.submit("bad") and file.submit("good")
        assert await sql.flush(1) and await file.flush(1)
        assert saved == ["good"]
        assert await sql.shutdown(1) and await file.shutdown(1)
    asyncio.run(scenario())
    assert metrics.dropped.labels("sql", "write_error")._value.get() == 1
    assert metrics.written.labels("sql")._value.get() == 0
    assert metrics.written.labels("jsonl")._value.get() == 1
    def broken(*_args, **_kwargs): raise RuntimeError("SYNTHETIC_PRIVATE_METRICS")
    metrics.call = broken
    writer = w.BoundedWriter("jsonl", capacity=1, batch_size=1, flush_interval=.01,
        consume=lambda batch: len(batch), metrics=metrics)
    writer.start()
    assert writer.submit("still works")
    assert asyncio.run(writer.shutdown(1))


def test_operational_usage_backpressures_instead_of_dropping_or_growing_tasks():
    from app.core import operational_usage as usage
    async def scenario():
        release = asyncio.Event()
        completed = []
        async def write():
            await release.wait()
            completed.append(True)
        for _ in range(4):
            await usage.submit_usage(write)
        assert len(usage._pending) == 4
        fifth = asyncio.create_task(usage.submit_usage(write))
        await asyncio.sleep(0)
        assert not fifth.done() and len(usage._pending) == 4
        release.set()
        await fifth
        await usage.drain_usage()
        assert len(completed) == 5 and not usage._pending
    asyncio.run(scenario())


def test_startup_is_idempotent_and_shutdown_stops_workers(client):
    original = observability._sql_writer, observability._jsonl_writer
    marked = [h for h in observability.structured_logger.handlers if getattr(h, observability._HANDLER_MARKER, False)]
    observability.configure_observability_logging()
    assert (observability._sql_writer, observability._jsonl_writer) == original
    assert [h for h in observability.structured_logger.handlers if getattr(h, observability._HANDLER_MARKER, False)] == marked
    assert client.portal.call(observability.shutdown_observability_writers)
    assert not any(writer.alive for writer in original)
    assert not observability.record_activity_event(user_id=None, event_type="auth.login", resource_type="user")


def test_generation_grace_timeout_is_not_producer_completion():
    from app.generation.generation_tasks import GenerationTaskManager
    async def scenario():
        manager = GenerationTaskManager()
        entered, release = asyncio.Event(), asyncio.Event()
        finalized = []
        async def worker(*_):
            try:
                entered.set()
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()  # A still-owned physical operation/finalization.
                finalized.append(True)
        manager.start(str(uuid4()), worker)
        await entered.wait()
        await manager.shutdown(grace_seconds=.001)
        barrier = asyncio.create_task(manager.drain())
        await asyncio.sleep(0)
        assert not barrier.done() and not finalized
        release.set()
        await barrier
        assert finalized == [True]
    asyncio.run(scenario())


def test_synthetic_measurements_no_loop_stall_and_batched_transactions(client):
    from app.core.activity_telemetry import activity_snapshot, persist_activity_batch
    from sqlalchemy import event
    from app.core.database import engine
    w = writers()
    release = threading.Event()
    entered = [threading.Event(), threading.Event()]
    def blocked(n):
        def consume(batch):
            entered[n].set()
            release.wait(2)
            return len(batch)
        return consume
    sql = w.BoundedWriter("sql", capacity=2, batch_size=1, flush_interval=.01, consume=blocked(0))
    file = w.BoundedWriter("jsonl", capacity=2, batch_size=1, flush_interval=.01, consume=blocked(1))
    sql.start(); file.start()
    async def scenario():
        sql.submit("blocked"); file.submit("blocked")
        for signal in entered:
            assert await asyncio.to_thread(signal.wait, 1)
        delays = []
        for _ in range(5):
            start = time.monotonic()
            await asyncio.sleep(.01)
            delays.append(max(0, time.monotonic() - start - .01))
        assert sql.submit("a") and sql.submit("b") and not sql.submit("overflow")
        release.set()
        start = time.monotonic()
        assert all(await asyncio.gather(sql.shutdown(1), file.shutdown(1)))
        return max(delays), time.monotonic() - start
    try:
        delay, drain = asyncio.run(scenario())
    finally:
        release.set()
        sql.stop(); file.stop()
        sql.thread.join(2); file.thread.join(2)
    assert delay < .2
    snapshots = [activity_snapshot(user_id=None, event_type="auth.login", resource_type="user") for _ in range(120)]
    transactions = []
    def committed(_connection): transactions.append(True)
    event.listen(engine, "commit", committed)
    try:
        for offset in range(0, 120, 50):
            assert persist_activity_batch(snapshots[offset:offset + 50], SessionLocal) == min(50, 120 - offset)
    finally:
        event.remove(engine, "commit", committed)
    assert len(transactions) == 3
    print(json.dumps({"LOG12_SYNTHETIC": {"max_loop_delay_ms": round(delay * 1000, 3),
        "drain_ms": round(drain * 1000, 3), "events": 120, "batch_sizes": [50, 50, 20], "transactions": len(transactions)}}))
