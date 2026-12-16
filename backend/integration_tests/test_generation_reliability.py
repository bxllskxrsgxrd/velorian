"""Generation reliability against the isolated PostgreSQL/S3 test services.

Provider responses and selected write failures are injected; all other database
operations, transactions, and SQL locks use the real PostgreSQL service.
"""
import asyncio
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import SessionLocal, engine
from app.core.models import AIUsageEvent, GenerationRun, GenerationRunStatus, Message
from app.core.observability import drain_observability_writes, safe_db_driver_code
from app.generation import generation_runs, generation_worker
from app.providers import chat_providers
from app.main import app


class CountingGroq:
    def __init__(self):
        self.chat = SimpleNamespace(completions=self)
        self.calls = 0
        self.waiting = None
        self.release = None

    async def create(self, **options):
        if not options.get("stream"):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=""))])
        self.calls += 1
        async def chunks():
            if self.waiting is not None:
                self.waiting.set()
                await self.release.wait()
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Saved partial "), finish_reason=None)], usage=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"), finish_reason="stop")], usage=None)
            yield SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2))
        return chunks()


def _events(response):
    return [json.loads(line) for line in response.text.splitlines() if line]


def _new_conversation(client):
    response = client.post("/api/conversations", json={"title": "GR4 isolated"})
    assert response.status_code == 200
    return response.json()["conversation"]["id"]


@pytest.mark.parametrize("failure", ["draft_once", "finalization_once", "finalization_permanent"])
def test_pg_write_failure_and_recovery_without_backend_restart(authenticated_client, monkeypatch, failure):
    assert engine.dialect.name == "postgresql"
    conversation_id = _new_conversation(authenticated_client)
    provider = CountingGroq()
    monkeypatch.setattr(chat_providers, "client", provider)
    failures = {"draft": 0, "finalization": 0}
    session_ids = []

    class FaultSession(Session):
        def execute(self, statement, *args, **kwargs):
            if failure == "draft_once" and getattr(statement, "is_update", False) and statement.table.name == "messages":
                failures["draft"] += 1
                if failures["draft"] == 1:
                    session_ids.append(self)
                    raise OperationalError("injected SQL", {}, SimpleNamespace(sqlstate="55P03"))
            return super().execute(statement, *args, **kwargs)

        def commit(self):
            terminal = any(isinstance(obj, GenerationRun) and obj.status in {
                GenerationRunStatus.COMPLETED, GenerationRunStatus.FAILED,
                GenerationRunStatus.STOPPED, GenerationRunStatus.INTERRUPTED,
            } for obj in self.identity_map.values())
            if terminal and failure != "draft_once":
                failures["finalization"] += 1
                session_ids.append(self)
                if failure == "finalization_permanent" or failures["finalization"] == 1:
                    raise OperationalError("injected SQL", {}, SimpleNamespace(sqlstate="55P03"))
            return super().commit()

    factory = sessionmaker(bind=engine, class_=FaultSession, expire_on_commit=False, autoflush=False)
    request_id = f"gr4-{uuid4().hex}"
    url = f"/api/conversations/{conversation_id}/stream"
    with monkeypatch.context() as fault:
        fault.setattr(generation_worker, "SessionLocal", factory)
        response = authenticated_client.post(url, data={"prompt": "First"}, headers={"X-Request-ID": request_id})
    assert response.status_code == 200
    first = _events(response)
    assert first[0]["type"] == "meta" and any(event["type"] == "delta" for event in first)
    assert provider.calls == 1
    authenticated_client.portal.call(drain_observability_writes)
    with SessionLocal() as db:
        old_run = db.scalar(select(GenerationRun).where(GenerationRun.conversation_id == conversation_id))
        old_message = db.get(Message, old_run.assistant_message_id)
        old_run_id, old_message_id = old_run.id, old_message.id
        usage = list(db.scalars(select(AIUsageEvent).where(AIUsageEvent.correlation_id == request_id)))
        assert len(usage) == 1 and usage[0].status == "success"
        if failure == "finalization_permanent":
            assert first[-1]["type"] == "error"
            assert old_run.status == GenerationRunStatus.RUNNING
            assert old_message.status == "streaming"
            assert old_message.content.startswith("Saved partial ")
        else:
            assert first[-1]["type"] == "done"
            assert old_run.status == GenerationRunStatus.COMPLETED
            assert old_message.content == "Saved partial answer"
    if failure == "draft_once":
        assert failures["draft"] >= 2
    else:
        assert failures["finalization"] == (3 if failure == "finalization_permanent" else 2)
        assert len({id(session) for session in session_ids}) == failures["finalization"]
    if failure != "finalization_permanent":
        return

    reconnect = authenticated_client.get(f"/api/generation-runs/{old_run_id}/stream",
        params={"conversation_id": conversation_id, "assistant_message_id": old_message_id})
    assert reconnect.status_code == 200
    reconnect_events = _events(reconnect)
    assert [event["type"] for event in reconnect_events] == ["snapshot", "error"]
    assert reconnect_events[0]["content"].startswith("Saved partial ")
    next_id = f"gr4-next-{uuid4().hex}"
    following = authenticated_client.post(url, data={"prompt": "Next"}, headers={"X-Request-ID": next_id})
    assert following.status_code == 200 and _events(following)[-1]["type"] == "done"
    assert provider.calls == 2
    authenticated_client.portal.call(drain_observability_writes)
    with SessionLocal() as db:
        assert db.get(GenerationRun, old_run_id).status == GenerationRunStatus.INTERRUPTED
        assert db.get(Message, old_message_id).content.startswith("Saved partial ")
        assert db.scalar(select(func.count()).select_from(GenerationRun).where(GenerationRun.conversation_id == conversation_id)) == 2
        assert db.scalar(select(func.count()).select_from(Message).where(Message.conversation_id == conversation_id)) == 4
        assert db.scalar(select(func.count()).select_from(AIUsageEvent).where(
            AIUsageEvent.correlation_id.in_([request_id, next_id]))) == 2


def test_pg_different_request_ids_do_not_start_parallel_same_branch(authenticated_client, monkeypatch):
    conversation_id = _new_conversation(authenticated_client)
    provider = CountingGroq()
    provider.waiting, provider.release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(chat_providers, "client", provider)
    url = f"/api/conversations/{conversation_id}/stream"
    first_id, second_id = f"gr4-a-{uuid4().hex}", f"gr4-b-{uuid4().hex}"
    async def scenario():
        headers = dict(authenticated_client.headers)
        cookies = dict(authenticated_client.cookies)
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver",
                cookies=cookies, headers=headers) as first_client,
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver",
                cookies=cookies, headers=headers) as second_client,
        ):
            first = asyncio.create_task(first_client.post(url, data={"prompt": "First"}, headers={"X-Request-ID": first_id}))
            try:
                await asyncio.wait_for(provider.waiting.wait(), timeout=5)
                second = await second_client.post(url, data={"prompt": "Second"}, headers={"X-Request-ID": second_id})
            finally:
                provider.release.set()
            return await asyncio.wait_for(first, timeout=10), second
    first, second = authenticated_client.portal.call(scenario)
    assert first.status_code == 200 and _events(first)[-1]["type"] == "done"
    assert second.status_code == 409 and second.json()["error"]["code"] == "GENERATION_ALREADY_ACTIVE"
    assert provider.calls == 1
    authenticated_client.portal.call(drain_observability_writes)
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(GenerationRun).where(GenerationRun.conversation_id == conversation_id)) == 1
        assert db.scalar(select(func.count()).select_from(Message).where(Message.conversation_id == conversation_id)) == 2
        assert db.scalar(select(func.count()).select_from(AIUsageEvent).where(AIUsageEvent.correlation_id == first_id)) == 1
        assert db.scalar(select(func.count()).select_from(AIUsageEvent).where(AIUsageEvent.correlation_id == second_id)) == 0


def test_pg_lock_timeout_includes_driver_wait_and_backoff(authenticated_client):
    assert engine.dialect.name == "postgresql"
    conversation_id = _new_conversation(authenticated_client)
    with SessionLocal() as db:
        message = Message(conversation_id=conversation_id, role="assistant", content="Initial", status="streaming")
        db.add(message)
        db.commit()
        message_id = message.id
    locker = SessionLocal()
    locker.scalar(select(Message).where(Message.id == message_id).with_for_update())
    attempts = []
    loop_gaps = []
    async def scenario():
        running = True
        async def heartbeat():
            last = time.perf_counter()
            while running:
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                loop_gaps.append(now - last)
                last = now
        task = asyncio.create_task(heartbeat())
        await asyncio.sleep(0)
        async def write():
            started = time.perf_counter()
            try:
                with SessionLocal() as db:
                    db.execute(update(Message).where(Message.id == message_id).values(content="Updated"))
                    db.commit()
            except DBAPIError as error:
                assert safe_db_driver_code(error) == "55P03"
                locker.rollback()
                raise
            finally:
                attempts.append(time.perf_counter() - started)
        started = time.perf_counter()
        try:
            await generation_worker._retry_generation_write(write, deadline=time.monotonic() + 10)
        finally:
            running = False
            await task
        return time.perf_counter() - started
    try:
        elapsed = asyncio.run(scenario())
    finally:
        locker.close()
    assert len(attempts) == 2
    assert attempts[0] >= 2.5  # Existing isolated PostgreSQL lock_timeout is 3000 ms.
    assert elapsed - sum(attempts) >= 0.04  # Existing first retry backoff is 50 ms.
    assert max(loop_gaps) >= 2.5  # Synchronous driver wait blocks this event loop.
    with SessionLocal() as db:
        assert db.get(Message, message_id).content == "Updated"
    print(f"GR4 SQL timings: first_driver_wait={attempts[0]:.3f}s second_sql={attempts[1]:.3f}s "
          f"total={elapsed:.3f}s max_loop_gap={max(loop_gaps):.3f}s")


@pytest.mark.parametrize("terminal", [GenerationRunStatus.STOPPED, GenerationRunStatus.COMPLETED])
def test_pg_terminal_commit_wins_recovery_race(authenticated_client, terminal):
    user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
    conversation_id = _new_conversation(authenticated_client)
    with SessionLocal() as db:
        user_message = Message(conversation_id=conversation_id, role="user", content="Old", status="done")
        db.add(user_message)
        db.flush()
        assistant = Message(conversation_id=conversation_id, role="assistant", content="Saved partial",
                            status="streaming", reply_to_id=user_message.id)
        db.add(assistant)
        db.flush()
        run, created = generation_runs.get_or_create_generation_run(user_id=user_id,
            conversation_id=conversation_id, branch_anchor_message_id=user_message.id,
            assistant_message_id=assistant.id, idempotency_key=f"chat:{uuid4().hex}",
            provider="groq", model="test-model", correlation_id=f"gr4-race-{uuid4().hex}", db=db)
        assert created
        db.commit()
        run_id, assistant_id = run.id, assistant.id
    generation_runs.start_generation_run(user_id=user_id, run_id=run_id)
    injected = False
    def competing_terminal(_connection, _cursor, statement, _parameters, _context, _many):
        nonlocal injected
        if not injected and statement.startswith("UPDATE generation_runs"):
            injected = True
            generation_runs.finalize_generation_run(user_id=user_id, run_id=run_id,
                status=terminal, assistant_content="Concurrent terminal text")
    event.listen(engine, "before_cursor_execute", competing_terminal)
    try:
        changed = generation_runs.interrupt_orphaned_generation_runs(
            user_id=user_id, conversation_id=conversation_id, run_id=run_id)
    finally:
        event.remove(engine, "before_cursor_execute", competing_terminal)
    assert injected and changed == []
    with SessionLocal() as db:
        assert db.get(GenerationRun, run_id).status == terminal
        assert db.get(Message, assistant_id).content == "Concurrent terminal text"
