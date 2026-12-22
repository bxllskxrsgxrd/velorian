"""Server IDs and task isolation, using only synthetic inputs and the isolated unit DB."""
import asyncio
import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID, uuid4

import anyio
import pytest
from sqlalchemy import select

from app.core import observability
from app.core.database import SessionLocal
from app.core.models import AIUsageEvent, GenerationRun
from app.providers import chat_providers


def contexts():
    from app.core import diagnostic_context
    return diagnostic_context


def diagnostics(caplog, name=None):
    events = [json.loads(record.getMessage()) for record in caplog.records
              if record.name == "velorian.observability" and record.getMessage().startswith("{")]
    return [event["diagnostic"] for event in events if "diagnostic" in event
            and (name is None or event["event"] == name)]


@pytest.mark.parametrize("client_id", ["SYNTHETIC_CLIENT_SECRET", "2ecf433a-086f-4f4b-9dfe-c8322d04c9f3"])
def test_http_ids_are_server_owned_unique_and_do_not_change_public_headers(client, caplog, client_id):
    caplog.clear()
    for _ in range(2):
        response = client.get("/health/live", headers={"X-Request-ID": client_id})
        assert response.status_code == 200 and response.headers["x-request-id"] == client_id
    events = diagnostics(caplog, "HTTP_REQUEST")
    assert len(events) == 2, "HTTP events must carry the validated diagnostic envelope"
    assert len({event["request_id"] for event in events}) == 2
    assert len({event["correlation_id"] for event in events}) == 2
    assert all(UUID(event["request_id"]).version == 4 for event in events)
    assert all(event["request_id"] != client_id and event["correlation_id"] != client_id for event in events)
    assert "SYNTHETIC_CLIENT_SECRET" not in caplog.text


def test_context_and_sequence_are_local_and_restore_after_failure_and_cancellation(caplog):
    c = contexts()
    async def scenario():
        roots = [c.DiagnosticContext.for_request() for _ in range(3)]
        async def task(root, fail):
            try:
                with c.diagnostic_scope(root):
                    observability.log_technical_event("info", "APPLICATION_READY")
                    await asyncio.sleep(0)
                    observability.log_technical_event("info", "APPLICATION_SHUTDOWN")
                    if fail:
                        raise asyncio.CancelledError()
                    raise ValueError("synthetic")
            except (ValueError, asyncio.CancelledError):
                assert c.current_context() is None
        await asyncio.gather(*(task(root, n == 0) for n, root in enumerate(roots)))
        return roots
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        roots = asyncio.run(scenario())
    events = diagnostics(caplog)
    assert len(events) == 6 and len({event["event_id"] for event in events}) == 6
    for root in roots:
        local = [event for event in events if event["correlation_id"] == root.correlation_id]
        assert [event["sequence"] for event in local] == [0, 1]
        assert local[0]["parent_event_id"] is None
        assert local[1]["parent_event_id"] == local[0]["event_id"]


def test_anyio_threads_and_deferred_writes_receive_immutable_snapshot(monkeypatch, caplog):
    c = contexts()
    seen = []
    def write(**_kwargs):
        seen.append(c.current_context())
        observability.log_technical_event("info", "APPLICATION_READY")
    monkeypatch.setattr(observability, "record_activity_event", write)
    async def scenario():
        root = c.DiagnosticContext.for_request()
        with c.diagnostic_scope(root):
            assert await anyio.to_thread.run_sync(c.current_context) == root
            observability.defer_activity_event(event_type="synthetic")
        await observability.drain_observability_writes()
        assert c.current_context() is None
        return root
    root = asyncio.run(scenario())
    assert len(seen) == 1 and seen[0].correlation_id == root.correlation_id
    assert diagnostics(caplog)[0]["request_id"] == root.request_id


def test_deferred_ai_usage_write_keeps_its_specific_attempt_after_caller_finishes(monkeypatch):
    c = contexts()
    seen = []
    monkeypatch.setattr(observability, "record_ai_usage_event", lambda **fields: seen.append(c.current_context()))
    usage_id = str(uuid4())
    async def scenario():
        root = c.DiagnosticContext.for_request()
        with c.diagnostic_scope(root):
            observability.defer_ai_usage_event(event_id=usage_id)
            assert c.current_context().usage_event_id is None
        await observability.drain_observability_writes()
        assert c.current_context() is None
        return root
    root = asyncio.run(scenario())
    assert seen[0].usage_event_id == usage_id and seen[0].correlation_id == root.correlation_id


def test_stream_can_resume_and_close_in_distinct_tasks_without_leaking_context(caplog):
    c = contexts()
    async def scenario():
        root = c.DiagnosticContext.for_request()
        seen = []
        async def source():
            try:
                for n in range(2):
                    seen.append(c.current_context())
                    observability.log_technical_event("info", "APPLICATION_READY")
                    yield n
            finally:
                seen.append(c.current_context())
        iterator = c.contextualize_stream(source(), root)
        assert await asyncio.create_task(anext(iterator)) == 0
        assert await asyncio.create_task(anext(iterator)) == 1
        await asyncio.create_task(iterator.aclose())
        assert c.current_context() is None
        assert all(context == root for context in seen)
    asyncio.run(scenario())
    events = diagnostics(caplog)
    assert [event["sequence"] for event in events] == [0, 1]
    assert events[1]["parent_event_id"] == events[0]["event_id"]


def test_memory_queue_uses_each_jobs_context_even_when_pumped_by_previous_job():
    c = contexts()
    from app.chat.memory_tasks import MemoryJob, MemoryTaskManager
    async def scenario():
        manager = MemoryTaskManager(concurrency=1)
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []
        user = str(uuid4())
        roots = [replace(c.DiagnosticContext.for_request(), user_id=user, generation_run_id=str(uuid4())) for _ in range(2)]
        async def process(job):
            seen.append((job.run_id, c.current_context()))
            if len(seen) == 1:
                entered.set()
                await release.wait()
            else:
                raise RuntimeError("SYNTHETIC_PRIVATE_MEMORY")
        for root in roots:
            with c.diagnostic_scope(root):
                assert manager.submit(MemoryJob(root.generation_run_id, user, str(uuid4()), "legacy", "Запомни: проект использует Python"), process)
        await entered.wait()
        release.set()
        await manager.drain()
        assert c.current_context() is None
        # A context-less legacy job must not inherit the previous operation either.
        assert manager.submit(MemoryJob(str(uuid4()), user, str(uuid4()), "legacy", "Запомни: проект использует Python"), process)
        await manager.drain()
        assert [context.correlation_id if context else None for _, context in seen] == [root.correlation_id for root in roots] + [None]
    asyncio.run(scenario())


@pytest.fixture
def synthetic_provider(monkeypatch):
    calls = []
    async def create(**options):
        calls.append((options.get("stream", False), contexts().capture_context()))
        if not options.get("stream"):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Synthetic title"))],
                                   usage=SimpleNamespace(prompt_tokens=5, completion_tokens=2))
        async def chunks():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Synthetic answer"), finish_reason="stop")],
                                  usage=SimpleNamespace(prompt_tokens=8, completion_tokens=3))
        return chunks()
    monkeypatch.setattr(chat_providers, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    return calls


def test_preflight_run_auxiliary_usage_replay_retry_edit_and_reconnect(authenticated_client, synthetic_provider, caplog):
    client = authenticated_client
    conversation = client.post("/api/conversations", json={"title": "Новый чат"}).json()["conversation"]["id"]
    caplog.clear()
    def send(key, **data):
        response = client.post(f"/api/conversations/{conversation}/stream", data={"prompt": "Synthetic question", **data},
                               headers={"X-Request-ID": key})
        assert response.status_code == 200
        return [json.loads(line) for line in response.text.splitlines()]
    first = send("SYNTHETIC_CLIENT_ROOT")
    meta = first[0]
    run = meta["generationRunId"]
    auxiliary = [context for stream, context in synthetic_provider if not stream]
    main = [context for stream, context in synthetic_provider if stream]
    assert auxiliary and main
    assert auxiliary[0].generation_run_id is None and main[0].generation_run_id == run
    root = main[0].correlation_id
    assert auxiliary[0].correlation_id == root
    assert main[0].request_id == auxiliary[0].request_id
    usage = diagnostics(caplog, "AI_USAGE")
    assert {event["correlation_id"] for event in usage} == {root}
    with SessionLocal() as db:
        stored = list(db.scalars(select(AIUsageEvent).where(AIUsageEvent.conversation_id == conversation)))
        persisted_run = db.get(GenerationRun, run)
        assert persisted_run.correlation_id == "SYNTHETIC_CLIENT_ROOT"
    assert {event["usage_event_id"] for event in usage} == {event.id for event in stored}
    assert all(event.correlation_id == "SYNTHETIC_CLIENT_ROOT" for event in stored)
    assert len({event["usage_event_id"] for event in usage}) == len(usage)
    before = len(synthetic_provider)
    send("SYNTHETIC_CLIENT_ROOT")
    reconnect = client.get(f"/api/generation-runs/{run}/stream", params={"conversation_id": conversation,
        "assistant_message_id": meta["assistantMessageId"]}, headers={"X-Request-ID": "SYNTHETIC_RECONNECT"})
    assert reconnect.status_code == 200 and len(synthetic_provider) == before
    subscriptions = diagnostics(caplog, "GENERATION_SUBSCRIPTION_OPENED")
    assert len(subscriptions) == 3
    assert {event["correlation_id"] for event in subscriptions} == {root}
    assert len({event["request_id"] for event in subscriptions}) == 3
    send("SYNTHETIC_RETRY", retry_message_id=meta["userMessage"]["id"])
    send("SYNTHETIC_EDIT", edit_message_id=meta["userMessage"]["id"], prompt="Synthetic edit")
    generation_roots = [event["correlation_id"] for event in diagnostics(caplog, "GENERATION_STARTED")]
    assert len(generation_roots) == 3 and len(set(generation_roots)) == 3
    assert "SYNTHETIC_CLIENT_ROOT" not in caplog.text


def test_generation_disconnect_and_stop_delivery_do_not_replace_worker_context(caplog, monkeypatch):
    c = contexts()
    from app.generation.generation_tasks import GenerationTaskManager, _event
    from app.generation import generation_routes
    from app.core.models import GenerationRunStatus
    async def scenario():
        manager = GenerationTaskManager()
        monkeypatch.setattr(generation_routes, "generation_task_manager", manager)
        root = replace(c.DiagnosticContext.for_request(), user_id=str(uuid4()), generation_run_id=str(uuid4()))
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []
        async def worker(publish, _cancel):
            entered.set()
            await release.wait()
            seen.append(c.current_context())
            observability.log_technical_event("info", "GENERATION_COMPLETED", status="completed")
            publish(_event("done"))
        with c.diagnostic_scope(root):
            queue = manager.start(root.generation_run_id, worker)
            response = generation_routes._generation_streaming_response(run_id=root.generation_run_id, queue=queue, meta_event=_event("meta"))
        iterator = response.body_iterator
        await anext(iterator)
        await iterator.aclose()
        await entered.wait()
        assert manager.has_task(root.generation_run_id)
        other = c.DiagnosticContext.for_request()
        with c.diagnostic_scope(other):
            bound = manager.bind_diagnostic_context(root.generation_run_id, root.user_id, str(uuid4()))
            assert bound.correlation_id == root.correlation_id and bound.request_id == other.request_id
            release.set()
            await manager._active[root.generation_run_id].task
        assert seen[0].correlation_id == root.correlation_id and seen[0].request_id == root.request_id
        assert c.current_context() is None
    asyncio.run(scenario())


def test_compact_retry_keeps_root_and_has_distinct_attempt_usage(authenticated_client, monkeypatch, caplog):
    from test_api import ContextRejectingCompletions, FakeGroq
    provider = ContextRejectingCompletions()
    monkeypatch.setattr(chat_providers, "client", FakeGroq(provider))
    client = authenticated_client
    chat = client.post("/api/conversations", json={"title": "Compact trace"}).json()["conversation"]["id"]
    assert '"type": "done"' in client.post(f"/api/conversations/{chat}/stream", data={"prompt": "Synthetic first"}).text
    caplog.clear()
    response = client.post(f"/api/conversations/{chat}/stream", data={"prompt": "Synthetic next"})
    assert '"type": "done"' in response.text and len(provider.calls) == 3
    attempts = diagnostics(caplog, "AI_PROVIDER_ATTEMPT_FINISHED")
    assert [event["metadata"]["attempt"] for event in attempts] == ["full", "compact"]
    assert len({event["correlation_id"] for event in attempts}) == 1
    assert len({event["generation_run_id"] for event in attempts}) == 1
    assert len({event["usage_event_id"] for event in attempts}) == 2
    assert {event["usage_event_id"] for event in attempts} == {event["usage_event_id"] for event in diagnostics(caplog, "AI_USAGE")}


def test_stop_http_delivery_has_own_request_while_cancelled_worker_keeps_origin(authenticated_client, caplog):
    from test_independent_generations import _seed_generation
    from app.generation.generation_tasks import generation_task_manager
    c = contexts()
    ids = _seed_generation(authenticated_client)
    async def start():
        root = replace(c.DiagnosticContext.for_request(), user_id=ids["user_id"],
            conversation_id=ids["conversation_id"], generation_run_id=ids["run_id"])
        entered = asyncio.Event()
        async def worker(_publish, _cancel):
            try:
                entered.set()
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                observability.log_technical_event("warning", "GENERATION_CANCELLED")
                raise
        with c.diagnostic_scope(root):
            queue = generation_task_manager.start(ids["run_id"], worker)
            generation_task_manager.unsubscribe(ids["run_id"], queue)
        await entered.wait()
        return root
    root = authenticated_client.portal.call(start)
    caplog.clear()
    result = authenticated_client.post(f"/api/messages/{ids['assistant_message_id']}/stop-generation",
                                       headers={"X-Request-ID": "SYNTHETIC_STOP"})
    assert result.status_code == 200 and result.json()["generation"]["status"] == "stopped"
    transport, = diagnostics(caplog, "HTTP_REQUEST")
    worker, = diagnostics(caplog, "GENERATION_CANCELLED")
    assert transport["generation_run_id"] == ids["run_id"]
    assert transport["correlation_id"] == worker["correlation_id"] == root.correlation_id
    assert transport["request_id"] != root.request_id and worker["request_id"] == root.request_id
    assert "SYNTHETIC_STOP" not in caplog.text


def test_memory_extraction_after_done_keeps_origin_during_unrelated_http(authenticated_client, monkeypatch, caplog):
    from test_memory_extraction import MemoryExtractionCompletions, FakeGroq
    from app.chat.memory_tasks import MemoryTaskManager
    from app.generation import generation_worker
    c = contexts()
    manager = MemoryTaskManager()
    monkeypatch.setattr(generation_worker, "memory_task_manager", manager)
    entered, release = asyncio.Event(), asyncio.Event()
    snapshots = []
    class Provider(MemoryExtractionCompletions):
        async def create(self, **options):
            snapshots.append((bool(options.get("response_format")), c.capture_context()))
            if options.get("response_format"):
                entered.set()
                await release.wait()
            return await super().create(**options)
    provider = Provider()
    monkeypatch.setattr(chat_providers, "client", FakeGroq(provider))
    client = authenticated_client
    chat = client.post("/api/conversations", json={"title": "Memory trace"}).json()["conversation"]["id"]
    caplog.clear()
    try:
        response = client.post(f"/api/conversations/{chat}/stream", data={"prompt": "Запомни: проект использует Python"})
        events = [json.loads(line) for line in response.text.splitlines()]
        assert events[-1]["type"] == "done"
        async def wait_started():
            await asyncio.wait_for(entered.wait(), 1)
        client.portal.call(wait_started)
        assert client.get("/health/live").status_code == 200
    finally:
        client.portal.call(release.set)
        client.portal.call(manager.drain)
        client.portal.call(observability.drain_observability_writes)
    chat_context = next(context for memory, context in snapshots if not memory)
    memory_context = next(context for memory, context in snapshots if memory)
    assert chat_context.correlation_id == memory_context.correlation_id
    assert chat_context.request_id == memory_context.request_id
    assert chat_context.generation_run_id == memory_context.generation_run_id == events[0]["generationRunId"]
    assert chat_context.usage_event_id != memory_context.usage_event_id
    memory_event, = [event for event in diagnostics(caplog, "AI_USAGE") if event["metadata"]["purpose"] == "memory_extraction"]
    assert memory_event["usage_event_id"] == memory_context.usage_event_id
    unrelated = [event for event in diagnostics(caplog, "HTTP_REQUEST") if event["metadata"].get("endpoint") == "/health/live"]
    assert unrelated[0]["correlation_id"] != memory_context.correlation_id


def test_binding_does_not_trust_sql_legacy_ids_or_cross_owner_and_cache_is_bounded():
    c = contexts()
    from app.generation.generation_tasks import GenerationTaskManager
    manager = GenerationTaskManager()
    owner, chat, run = (str(uuid4()) for _ in range(3))
    first = c.DiagnosticContext.for_request()
    with c.diagnostic_scope(first):
        manager.bind_diagnostic_context(run, owner, chat)
    other = c.DiagnosticContext.for_request()
    with c.diagnostic_scope(other):
        foreign = manager.bind_diagnostic_context(run, str(uuid4()), chat)
        assert foreign.correlation_id == other.correlation_id
    with c.diagnostic_scope(other):
        same = manager.bind_diagnostic_context(run, owner, chat)
        assert same.correlation_id == first.correlation_id and same.request_id == other.request_id
    for _ in range(1024):
        with c.diagnostic_scope(c.DiagnosticContext.for_request()):
            manager.bind_diagnostic_context(str(uuid4()), owner, chat)
    with c.diagnostic_scope(other):
        evicted = manager.bind_diagnostic_context(run, owner, chat)
        assert evicted.correlation_id == other.correlation_id and evicted.parent_event_id is None
    # A new manager/process never derives an original root from a historical client-controlled SQL value.
    with c.diagnostic_scope(other):
        recovered = GenerationTaskManager().bind_diagnostic_context(run, owner, chat)
        assert recovered.correlation_id == other.correlation_id and recovered.generation_run_id == run


@pytest.mark.parametrize("error", [ValueError("synthetic"), asyncio.CancelledError()])
def test_http_middleware_resets_context_on_exception_and_cancellation(monkeypatch, error):
    import app.main as main
    from starlette.requests import Request
    c = contexts()
    monkeypatch.setattr(main, "verify_csrf", lambda request: None)
    async def scenario():
        async def fail(request):
            assert c.current_context().request_id != "SYNTHETIC_CLIENT"
            raise error
        request = Request({"type": "http", "method": "GET", "path": "/synthetic", "headers": [(b"x-request-id", b"SYNTHETIC_CLIENT")]})
        with pytest.raises(type(error)):
            await main.observability_middleware(request, fail)
        assert c.current_context() is None
    asyncio.run(scenario())


def test_context_is_available_to_existing_preparation_memory_context_summary_and_rag(authenticated_client, monkeypatch, synthetic_provider):
    from app.generation import generation_routes as routes
    c = contexts()
    seen = []
    def observe(name, function):
        def call(*args, **kwargs):
            seen.append((name, c.capture_context()))
            return function(*args, **kwargs)
        return call
    def observe_async(name, function):
        async def call(*args, **kwargs):
            seen.append((name, c.capture_context()))
            return await function(*args, **kwargs)
        return call
    monkeypatch.setattr(routes, "prepare_project_attachments", observe_async("attachments", routes.prepare_project_attachments))
    monkeypatch.setattr(routes, "retrieve_relevant_memory_async", observe_async("memory", routes.retrieve_relevant_memory_async))
    monkeypatch.setattr(routes, "build_chat_context", observe("context", routes.build_chat_context))
    monkeypatch.setattr(routes, "_update_branch_summary", observe_async("summary", routes._update_branch_summary))
    client = authenticated_client
    chat = client.post("/api/conversations", json={"title": "Preparation"}).json()["conversation"]["id"]
    result = client.post(f"/api/conversations/{chat}/stream", data={"prompt": "Synthetic knowledge", "search_mode": "knowledge"})
    assert result.status_code == 200 and '"type": "done"' in result.text
    assert {name for name, _ in seen} == {"attachments", "memory", "context", "summary"}
    assert len({context.correlation_id for _, context in seen}) == 1
    assert next(context for name, context in seen if name == "attachments").generation_run_id is None
    assert all(context.conversation_id == chat for _, context in seen)
    assert all(context.generation_run_id is not None for name, context in seen if name != "attachments")


def test_parallel_http_users_and_same_owner_chats_do_not_mix_context(authenticated_client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    c = contexts()
    client = authenticated_client
    first_user = client.get("/api/auth/me").json()["user"]["id"]
    first_chats = [client.post("/api/conversations", json={"title": "Parallel"}).json()["conversation"]["id"] for _ in range(2)]
    first_headers = {"Cookie": "; ".join(f"{key}={value}" for key, value in client.cookies.items()),
                     "X-CSRF-Token": client.headers["X-CSRF-Token"]}
    identity = "trace-" + uuid4().hex
    registered = client.post("/api/auth/register", json={"login": identity, "email": identity + "@example.test", "password": "synthetic-password"}).json()
    second_user = registered["user"]["id"]
    client.headers["X-CSRF-Token"] = registered["csrfToken"]
    second_chat = client.post("/api/conversations", json={"title": "Parallel"}).json()["conversation"]["id"]
    second_headers = {"Cookie": "; ".join(f"{key}={value}" for key, value in client.cookies.items()),
                      "X-CSRF-Token": registered["csrfToken"]}
    barrier = asyncio.Event()
    seen = []
    async def create(**options):
        seen.append(c.capture_context())
        if len(seen) == 3:
            barrier.set()
        await asyncio.wait_for(barrier.wait(), 2)
        async def chunks():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Synthetic"), finish_reason="stop")], usage=None)
        return chunks()
    monkeypatch.setattr(chat_providers, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    cases = [(first_chats[0], first_headers, first_user), (first_chats[1], first_headers, first_user),
             (second_chat, second_headers, second_user)]
    def send(n):
        chat, headers, _ = cases[n]
        return client.post(f"/api/conversations/{chat}/stream", data={"prompt": "Synthetic question"},
                           headers={**headers, "X-Request-ID": f"synthetic-parallel-{n}"})
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(send, n) for n in range(3)]
        responses = [future.result(timeout=5) for future in futures]
    assert all(response.status_code == 200 and '"type": "done"' in response.text for response in responses)
    assert {(context.conversation_id, context.user_id) for context in seen} == {(chat, user) for chat, _, user in cases}
    assert len({context.request_id for context in seen}) == len({context.correlation_id for context in seen}) == 3


def test_nested_envelope_cannot_bypass_privacy_and_whole_record_byte_limit(monkeypatch, caplog):
    from app.core import event_catalog as catalog
    from app.core.event_contracts import build_event, serialize_event
    c = contexts()
    nested = json.loads(serialize_event(build_event("AI_USAGE", level="INFO")))
    nested["metadata"] = {"model": "SYNTHETIC_PRIVATE_KEY", "prompt": "SYNTHETIC_PRIVATE_PROMPT"}
    raw = json.dumps({"event": "AI_USAGE", "level": "INFO", "diagnostic": nested})
    rendered = observability.SafeProductionFormatter().format(logging.LogRecord("velorian.observability", 20, "", 0, raw, (), None))
    assert "SYNTHETIC_PRIVATE" not in rendered
    value = "я" * 500
    spec = catalog.EventSpec("synthetic.big", "system", frozenset({"INFO"}), frozenset(),
        {f"part{n}": catalog.choices(value) for n in range(4)}, "best_effort", "synthetic size probe")
    monkeypatch.setattr(catalog, "EVENT_REGISTRY", {**catalog.EVENT_REGISTRY, spec.event_type: spec})
    with c.diagnostic_scope(c.DiagnosticContext.for_request()):
        observability.log_technical_event("info", spec.event_type, **{f"part{n}": value for n in range(4)})
        observability.log_technical_event("info", spec.event_type, **{f"part{n}": value for n in range(3)})
    written = [record.getMessage() for record in caplog.records if record.name == "velorian.observability"]
    assert len(written) == 1 and len(written[0].encode("utf-8")) <= 8192
    assert json.loads(written[0])["diagnostic"]["parent_event_id"] is None
