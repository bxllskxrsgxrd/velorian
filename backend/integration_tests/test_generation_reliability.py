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
from sqlalchemy import event, func, select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import SessionLocal, engine
from app.core.models import AIUsageEvent, Attachment, GenerationRun, GenerationRunStatus, Message
from app.core.observability import drain_observability_writes
from app.documents.storage import S3FileStorage, get_file_storage
from app.generation import generation_runs, generation_tasks, generation_worker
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
    # PR.2 admission is evaluated before the branch conflict; keep the
    # production per-user limit and require its precise controlled refusal.
    assert second.status_code == 429 and second.json()["error"]["code"] == "AI_USER_GENERATION_LIMIT"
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
    user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
    with SessionLocal() as db:
        prompt = Message(conversation_id=conversation_id, role="user", content="Prompt", status="done")
        db.add(prompt)
        db.flush()
        message = Message(conversation_id=conversation_id, role="assistant", content="Initial",
                          status="streaming", reply_to_id=prompt.id)
        db.add(message)
        db.flush()
        run, _ = generation_runs.get_or_create_generation_run(user_id=user_id,
            conversation_id=conversation_id, branch_anchor_message_id=prompt.id,
            assistant_message_id=message.id, idempotency_key=f"chat:{uuid4().hex}", db=db)
        db.commit()
        message_id = message.id
    generation_runs.start_generation_run(user_id=user_id, run_id=run.id)
    spec = SimpleNamespace(assistant_message_id=message_id, run_id=run.id, request_id="gr4-lock",
                           model=SimpleNamespace(provider="groq", provider_model="test-model"))
    checked_out_before = engine.pool.checkedout()
    locker = SessionLocal()
    locker.scalar(select(Message).where(Message.id == message_id).with_for_update())
    attempts = []
    loop_gaps = []
    first_failure = asyncio.Event()
    async def scenario():
        loop = asyncio.get_running_loop()
        class MeasuredSession(Session):
            def execute(self, statement, *args, **kwargs):
                started = time.perf_counter()
                try:
                    return super().execute(statement, *args, **kwargs)
                except DBAPIError:
                    loop.call_soon_threadsafe(first_failure.set)
                    raise
                finally:
                    if getattr(statement, "is_update", False) and statement.table.name == "messages":
                        attempts.append(time.perf_counter() - started)
        factory = sessionmaker(bind=engine, class_=MeasuredSession, expire_on_commit=False, autoflush=False)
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
        started = time.perf_counter()
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(generation_worker, "SessionLocal", factory)
                write = asyncio.create_task(generation_worker._save_generation_draft(
                    spec, "Updated", deadline=time.monotonic() + 10))
                await first_failure.wait()
                locker.rollback()
                assert await write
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
    assert max(loop_gaps) < 0.5  # Independent coroutines must run during the driver wait.
    with SessionLocal() as db:
        assert db.get(Message, message_id).content == "Updated"
    assert engine.pool.checkedout() == checked_out_before
    print(f"GR4.1 SQL timings: first_driver_wait={attempts[0]:.3f}s second_sql={attempts[1]:.3f}s "
          f"total={elapsed:.3f}s max_loop_gap={max(loop_gaps):.3f}s")


def test_pg_finalization_lock_does_not_stall_independent_tasks(authenticated_client):
    user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
    conversation_id = _new_conversation(authenticated_client)
    with SessionLocal() as db:
        prompt = Message(conversation_id=conversation_id, role="user", content="Prompt", status="done")
        db.add(prompt)
        db.flush()
        assistant = Message(conversation_id=conversation_id, role="assistant", content="Partial",
                            status="streaming", reply_to_id=prompt.id)
        db.add(assistant)
        db.flush()
        run, _ = generation_runs.get_or_create_generation_run(user_id=user_id,
            conversation_id=conversation_id, branch_anchor_message_id=prompt.id,
            assistant_message_id=assistant.id, idempotency_key=f"chat:{uuid4().hex}", db=db)
        db.commit()
        run_id = run.id
    generation_runs.start_generation_run(user_id=user_id, run_id=run_id)
    locker = SessionLocal()
    locker.scalar(select(GenerationRun).where(GenerationRun.id == run_id).with_for_update())
    loop_gaps = []
    async def scenario():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        def before_sql(_connection, _cursor, statement, parameters, _context, _many):
            if statement.startswith("UPDATE generation_runs") and run_id in str(parameters):
                loop.call_soon_threadsafe(entered.set)
        event.listen(engine, "before_cursor_execute", before_sql)
        running = True
        async def heartbeat():
            last = time.perf_counter()
            while running:
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                loop_gaps.append(now - last)
                last = now
        pulse = asyncio.create_task(heartbeat())
        await asyncio.sleep(0)
        try:
            task = asyncio.create_task(generation_worker._finalize_generation_with_retries(
                user_id=user_id, run_id=run_id, status=GenerationRunStatus.COMPLETED,
                assistant_content="Partial answer"))
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert not task.done()
            locker.rollback()
            result, changed = await task
            assert result.status == GenerationRunStatus.COMPLETED and changed
        finally:
            locker.rollback()
            event.remove(engine, "before_cursor_execute", before_sql)
            running = False
            await pulse
    try:
        asyncio.run(scenario())
    finally:
        locker.close()
    assert max(loop_gaps) < 0.5
    with SessionLocal() as db:
        assert db.get(Message, assistant.id).content == "Partial answer"


def test_pg_completion_wait_allows_other_conversation_to_finish(authenticated_client):
    user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
    def seed():
        conversation_id = _new_conversation(authenticated_client)
        with SessionLocal() as db:
            prompt = Message(conversation_id=conversation_id, role="user", content="Prompt", status="done")
            db.add(prompt)
            db.flush()
            assistant = Message(conversation_id=conversation_id, role="assistant", content="Partial",
                                status="streaming", reply_to_id=prompt.id)
            db.add(assistant)
            db.flush()
            run, _ = generation_runs.get_or_create_generation_run(user_id=user_id,
                conversation_id=conversation_id, branch_anchor_message_id=prompt.id,
                assistant_message_id=assistant.id, idempotency_key=f"chat:{uuid4().hex}", db=db)
            db.commit()
        generation_runs.start_generation_run(user_id=user_id, run_id=run.id)
        return SimpleNamespace(user_id=user_id, conversation_id=conversation_id,
            assistant_message_id=assistant.id, run_id=run.id, request_id=f"gr41-{uuid4().hex}"), assistant.id
    first_spec, first_message_id = seed()
    second_spec, second_message_id = seed()
    locker = SessionLocal()
    locker.scalar(select(GenerationRun).where(GenerationRun.id == first_spec.run_id).with_for_update())
    async def scenario():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        def before_sql(_connection, _cursor, statement, parameters, _context, _many):
            if statement.startswith("UPDATE generation_runs") and first_spec.run_id in str(parameters):
                loop.call_soon_threadsafe(entered.set)
        event.listen(engine, "before_cursor_execute", before_sql)
        first = asyncio.create_task(generation_worker._complete_generation(first_spec, "First answer", []))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert not first.done()
            second, changed = await asyncio.wait_for(
                generation_worker._complete_generation(second_spec, "Second answer",
                    [("result.txt", "Generated content")]), timeout=1)
            assert changed and second.status == GenerationRunStatus.COMPLETED
            assert not first.done()
        finally:
            locker.rollback()
            event.remove(engine, "before_cursor_execute", before_sql)
        first_result, first_changed = await first
        assert first_changed and first_result.status == GenerationRunStatus.COMPLETED
    try:
        asyncio.run(scenario())
    finally:
        locker.close()
    with SessionLocal() as db:
        assert db.get(Message, first_message_id).content == "First answer"
        assert db.get(Message, second_message_id).content == "Second answer"
        attachment = db.scalar(select(Attachment).where(Attachment.message_id == second_message_id))
        assert attachment is not None
        storage_key = attachment.storage_key
    storage = get_file_storage()
    assert isinstance(storage, S3FileStorage)
    assert asyncio.run(storage.get(storage_key)) == b"Generated content"


def test_pg_cancelled_write_finishes_before_stop_and_cannot_overwrite_it(authenticated_client):
    user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
    conversation_id = _new_conversation(authenticated_client)
    with SessionLocal() as db:
        prompt = Message(conversation_id=conversation_id, role="user", content="Prompt", status="done")
        db.add(prompt)
        db.flush()
        assistant = Message(conversation_id=conversation_id, role="assistant", content="Partial",
                            status="streaming", reply_to_id=prompt.id)
        db.add(assistant)
        db.flush()
        run, _ = generation_runs.get_or_create_generation_run(user_id=user_id,
            conversation_id=conversation_id, branch_anchor_message_id=prompt.id,
            assistant_message_id=assistant.id, idempotency_key=f"chat:{uuid4().hex}", db=db)
        db.commit()
        run_id, assistant_id = run.id, assistant.id
    generation_runs.start_generation_run(user_id=user_id, run_id=run_id)
    spec = SimpleNamespace(assistant_message_id=assistant_id, run_id=run_id, request_id="gr41-cancel",
                           model=SimpleNamespace(provider="groq", provider_model="test-model"))
    locker = SessionLocal()
    locker.scalar(select(Message).where(Message.id == assistant_id).with_for_update())
    async def scenario():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        def before_sql(_connection, _cursor, statement, parameters, _context, _many):
            if statement.startswith("UPDATE messages") and assistant_id in str(parameters):
                loop.call_soon_threadsafe(entered.set)
        event.listen(engine, "before_cursor_execute", before_sql)
        write = asyncio.create_task(generation_worker._save_generation_draft(
            spec, "Partial extension", deadline=time.monotonic() + 10))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            write.cancel()
            assert not write.done()  # Cancellation must not abandon the in-flight SQL transaction.
        finally:
            locker.rollback()
            event.remove(engine, "before_cursor_execute", before_sql)
        with pytest.raises(asyncio.CancelledError):
            await write
    try:
        asyncio.run(scenario())
    finally:
        locker.close()
    stopped, changed = generation_runs.finalize_generation_run(user_id=user_id, run_id=run_id,
        status=GenerationRunStatus.STOPPED, assistant_content="Stopped partial")
    assert changed and stopped.status == GenerationRunStatus.STOPPED
    with SessionLocal() as db:
        assert db.get(Message, assistant_id).content == "Stopped partial"


def test_pg_stop_write_wait_does_not_stall_loop(authenticated_client):
    user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
    conversation_id = _new_conversation(authenticated_client)
    with SessionLocal() as db:
        prompt = Message(conversation_id=conversation_id, role="user", content="Prompt", status="done")
        db.add(prompt)
        db.flush()
        assistant = Message(conversation_id=conversation_id, role="assistant", content="Partial",
                            status="streaming", reply_to_id=prompt.id)
        db.add(assistant)
        db.flush()
        run, _ = generation_runs.get_or_create_generation_run(user_id=user_id,
            conversation_id=conversation_id, branch_anchor_message_id=prompt.id,
            assistant_message_id=assistant.id, idempotency_key=f"chat:{uuid4().hex}", db=db)
        db.commit()
        run_id, assistant_id = run.id, assistant.id
    generation_runs.start_generation_run(user_id=user_id, run_id=run_id)
    locker = SessionLocal()
    locker.scalar(select(GenerationRun).where(GenerationRun.id == run_id).with_for_update())
    async def scenario():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        def before_sql(_connection, _cursor, statement, parameters, _context, _many):
            if statement.startswith("UPDATE generation_runs") and run_id in str(parameters):
                loop.call_soon_threadsafe(entered.set)
        event.listen(engine, "before_cursor_execute", before_sql)
        gaps = []
        running = True
        async def heartbeat():
            last = time.perf_counter()
            while running:
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                gaps.append(now - last)
                last = now
        pulse = asyncio.create_task(heartbeat())
        headers = dict(authenticated_client.headers)
        cookies = dict(authenticated_client.cookies)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver",
                                         headers=headers, cookies=cookies) as client:
                stop = asyncio.create_task(client.post(f"/api/messages/{assistant_id}/stop-generation"))
                await asyncio.wait_for(entered.wait(), timeout=5)
                assert not stop.done()
                locker.rollback()
                result = await stop
            assert result.status_code == 200
            assert result.json()["generation"]["status"] == "stopped"
        finally:
            locker.rollback()
            event.remove(engine, "before_cursor_execute", before_sql)
            running = False
            await pulse
        return max(gaps)
    try:
        max_gap = authenticated_client.portal.call(scenario)
    finally:
        locker.close()
    assert max_gap < 0.5


def test_pg_shutdown_does_not_recover_task_still_waiting_on_write(authenticated_client, monkeypatch):
    user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
    conversation_id = _new_conversation(authenticated_client)
    with SessionLocal() as db:
        prompt = Message(conversation_id=conversation_id, role="user", content="Prompt", status="done")
        db.add(prompt)
        db.flush()
        assistant = Message(conversation_id=conversation_id, role="assistant", content="",
                            status="streaming", reply_to_id=prompt.id)
        db.add(assistant)
        db.flush()
        run, _ = generation_runs.get_or_create_generation_run(user_id=user_id,
            conversation_id=conversation_id, branch_anchor_message_id=prompt.id,
            assistant_message_id=assistant.id, idempotency_key=f"chat:{uuid4().hex}", db=db)
        db.commit()
        run_id, assistant_id = run.id, assistant.id
    spec = generation_worker.ChatGenerationSpec(run_id=run_id, user_id=user_id,
        conversation_id=conversation_id, user_message_id=prompt.id, user_message_content="Prompt",
        assistant_message_id=assistant_id, prompt="Prompt", request_id=f"gr41-{uuid4().hex}",
        ai_messages=[], web_search=False, model=SimpleNamespace(provider="groq", provider_model="test-model"),
        task_type="chat", prompt_version="chat:v1")
    async def provider(*_args, **_kwargs):
        yield "Saved partial"
        await asyncio.Event().wait()
    monkeypatch.setattr(generation_worker, "_stream_ai_deltas", provider)
    locker = SessionLocal()
    locker.scalar(select(Message).where(Message.id == assistant_id).with_for_update())
    async def scenario():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        def before_sql(_connection, _cursor, statement, parameters, _context, _many):
            if statement.startswith("UPDATE messages") and assistant_id in str(parameters):
                loop.call_soon_threadsafe(entered.set)
        event.listen(engine, "before_cursor_execute", before_sql)
        manager = generation_tasks.GenerationTaskManager()
        queue = manager.start(run_id,
            lambda publish, cancel: generation_worker._execute_chat_generation(spec, publish, cancel),
            assistant_message_id=assistant_id, request_id=spec.request_id)
        managed_task = manager._active[run_id].task
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            started = time.perf_counter()
            await asyncio.wait_for(manager.shutdown(), timeout=2)
            assert time.perf_counter() - started < 2
            assert not managed_task.done()  # SQL still owns the transaction.
            assert manager.has_task(run_id)
        finally:
            locker.rollback()
            event.remove(engine, "before_cursor_execute", before_sql)
            manager.unsubscribe(run_id, queue)
        await asyncio.wait_for(managed_task, timeout=5)
    try:
        asyncio.run(scenario())
    finally:
        locker.close()
    with SessionLocal() as db:
        assert db.get(GenerationRun, run_id).status == GenerationRunStatus.INTERRUPTED
        message = db.get(Message, assistant_id)
        assert message.status == "cancelled" and message.content == "Saved partial"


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
