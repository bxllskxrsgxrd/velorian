import asyncio
import json
import logging
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from google.genai import types as genai_types
from groq import APIConnectionError
from sqlalchemy.exc import OperationalError
from sqlalchemy import select

from app.core import observability
from app.core.database import SessionLocal
from app.core.models import AIUsageEvent, Conversation, User
from app.auth.auth import hash_password
from app.providers import chat_providers
from app.providers import ai_usage
from app.providers import groq_diagnostics
from app.generation import generation_routes, generation_tasks
from app.generation import generation_worker
from test_independent_generations import _seed_generation, _run_worker

pytestmark = pytest.mark.usefixtures("synthetic_event_policy")


def _events(caplog, name):
    return [json.loads(record.getMessage()) for record in caplog.records
            if record.name == "velorian.observability" and record.getMessage().startswith("{")
            and json.loads(record.getMessage()).get("event") == name]


@pytest.mark.parametrize("reason,normalized", [("stop", "stop"), ("length", "output_limit"),
                                            ("content_filter", "safety"), ("tool_calls", "tool_call")])
def test_groq_terminal_chunk_records_actual_reason_and_usage_without_changing_deltas(caplog, reason, normalized):
    class Completions:
        async def create(self, **options):
            assert options["max_completion_tokens"] == chat_providers.settings.max_output_tokens
            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"), finish_reason=None)], usage=None)
                other_reason = "length" if reason != "length" else "stop"
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason=reason),
                                               SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason=other_reason)], usage=None)
                yield SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3))
            return chunks()

    model = chat_providers.ChatModelSpec("m", "M", "M", "groq", "provider-model")
    providers = chat_providers.ChatProviders(SimpleNamespace(chat=SimpleNamespace(completions=Completions())), None, 5)
    state = chat_providers.ProviderUsageState()
    async def consume():
        return [part async for part in chat_providers._stream_ai_deltas(
            [{"role": "user", "content": "private prompt"}], "user", "conversation", False, model,
            providers=providers, task_type="chat", prompt_version="chat:v1",
            correlation_id="corr", run_id="run", attempt="full", usage_state=state)]
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        assert asyncio.run(consume()) == ["answer"]
    event, = _events(caplog, "AI_PROVIDER_ATTEMPT_FINISHED")
    prepared, = _events(caplog, "AI_FINAL_CONTEXT")
    assert prepared["run_id"] == "run"
    assert prepared["output_limit"] == chat_providers.settings.max_output_tokens
    assert (event["run_id"], event["correlation_id"], event["attempt"]) == ("run", "corr", "full")
    assert (event["finish_reason_raw"], event["finish_reason"]) == (reason, normalized)
    assert (event["output_limit"], event["input_tokens"], event["output_tokens"]) == (chat_providers.settings.max_output_tokens, 12, 3)
    assert "private prompt" not in caplog.text


@pytest.mark.parametrize("reason,normalized", [("STOP", "stop"), ("MAX_TOKENS", "output_limit"),
                                            ("SAFETY", "safety"), ("OTHER", "other"),
                                            ("MALFORMED_RESPONSE", "other"),
                                            ("FINISH_REASON_UNSPECIFIED", "unknown")])
def test_gemini_terminal_chunk_records_reason_without_text(caplog, reason, normalized):
    class Models:
        async def generate_content_stream(self, **options):
            assert options["config"].max_output_tokens == chat_providers.settings.max_output_tokens
            async def chunks():
                yield SimpleNamespace(text="answer", candidates=[], usage_metadata=None)
                other_reason = "MAX_TOKENS" if reason != "MAX_TOKENS" else "STOP"
                yield SimpleNamespace(text=None, candidates=[SimpleNamespace(finish_reason=genai_types.FinishReason(reason)),
                                                        SimpleNamespace(finish_reason=genai_types.FinishReason(other_reason))], usage_metadata=None)
            return chunks()

    model = chat_providers.ChatModelSpec("m", "M", "M", "gemini", "provider-model")
    providers = chat_providers.ChatProviders(None, SimpleNamespace(models=Models()), 5)
    async def consume():
        return [part async for part in chat_providers._stream_ai_deltas(
            [{"role": "user", "content": "private prompt"}], "user", "conversation", False, model,
            providers=providers, task_type="chat", prompt_version="chat:v1",
            correlation_id="corr", run_id="run", attempt="compact")]
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        assert asyncio.run(consume()) == ["answer"]
    event, = _events(caplog, "AI_PROVIDER_ATTEMPT_FINISHED")
    assert (event["finish_reason_raw"], event["finish_reason"], event["attempt"]) == (reason, normalized, "compact")
    assert "input_tokens" not in event and "output_tokens" not in event


def test_gemini_prompt_block_is_recorded_separately_from_finish_reason(caplog):
    class Models:
        async def generate_content_stream(self, **_options):
            async def chunks():
                yield SimpleNamespace(text=None, candidates=[], usage_metadata=None,
                    prompt_feedback=SimpleNamespace(block_reason=genai_types.BlockedReason.SAFETY))
            return chunks()
    model = chat_providers.ChatModelSpec("m", "M", "M", "gemini", "provider-model")
    providers = chat_providers.ChatProviders(None, SimpleNamespace(models=Models()), 5)
    async def consume():
        return [part async for part in chat_providers._stream_ai_deltas(
            [], "user", "conversation", False, model, providers=providers,
            task_type="chat", prompt_version="chat:v1", correlation_id="corr", run_id="run")]
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        assert asyncio.run(consume()) == []
    event, = _events(caplog, "AI_PROVIDER_ATTEMPT_FINISHED")
    assert event["finish_reason"] == "unknown"
    assert event["prompt_block_reason_raw"] == "SAFETY"
    assert event["prompt_block_reason"] == "safety"


def test_unknown_reason_and_usage_remain_unknown(caplog):
    class Completions:
        async def create(self, **_options):
            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"),
                                                           finish_reason="private provider secret gsk_test")], usage=None)
            return chunks()
    model = chat_providers.ChatModelSpec("m", "M", "M", "groq", "provider-model")
    providers = chat_providers.ChatProviders(SimpleNamespace(chat=SimpleNamespace(completions=Completions())), None, 5)
    async def consume():
        return [part async for part in chat_providers._stream_ai_deltas(
            [], "user", "conversation", False, model, providers=providers,
            task_type="chat", prompt_version="chat:v1", correlation_id="corr", run_id="run")]
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        assert asyncio.run(consume()) == ["answer"]
    event, = _events(caplog, "AI_PROVIDER_ATTEMPT_FINISHED")
    assert event["finish_reason"] == "unknown"
    assert "finish_reason_raw" not in event and "output_tokens" not in event
    assert "private provider secret" not in caplog.text


def test_full_and_compact_attempts_link_distinct_usage_events(client, caplog):
    with SessionLocal() as db:
        user = User(login="diagnostic-attempts", email="diagnostic-attempts@example.test",
                    password_hash=hash_password("test-password"))
        db.add(user)
        db.flush()
        conversation = Conversation(user_id=user.id, title="Attempts")
        db.add(conversation)
        db.commit()
        user_id, conversation_id = user.id, conversation.id

    class Completions:
        async def create(self, **_options):
            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"), finish_reason="stop")],
                                      usage=SimpleNamespace(prompt_tokens=2, completion_tokens=1))
            return chunks()
    model = chat_providers.ChatModelSpec("m", "M", "M", "groq", "provider-model")
    providers = chat_providers.ChatProviders(SimpleNamespace(chat=SimpleNamespace(completions=Completions())), None, 5)
    async def consume():
        for attempt in ("full", "compact"):
            assert [part async for part in chat_providers._stream_ai_deltas(
                [], user_id, conversation_id, False, model, providers=providers,
                task_type="chat", prompt_version="chat:v1", correlation_id="shared-correlation",
                run_id="same-run", attempt=attempt)] == ["answer"]
        await observability.drain_observability_writes()
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        asyncio.run(consume())
    events = _events(caplog, "AI_PROVIDER_ATTEMPT_FINISHED")
    assert [event["attempt"] for event in events] == ["full", "compact"]
    with SessionLocal() as db:
        usage_ids = set(db.scalars(select(AIUsageEvent.id).where(AIUsageEvent.correlation_id == "shared-correlation")))
    assert len(usage_ids) == 2
    assert {event["usage_event_id"] for event in events} == usage_ids


def test_safe_driver_code_comes_from_structured_fields_only():
    sqlite_error = sqlite3.OperationalError("PRIVATE database is locked")
    sqlite_error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    error = OperationalError("PRIVATE SQL", {"secret": "PRIVATE PARAMS"}, sqlite_error)
    assert observability.safe_db_driver_code(error) == "SQLITE_BUSY"
    assert observability.safe_db_driver_code(OperationalError("PRIVATE SQL", {}, sqlite3.OperationalError("database is locked"))) is None
    assert observability.safe_db_driver_code(OperationalError("PRIVATE SQL", {}, SimpleNamespace(sqlstate="40P01"))) == "40P01"


def test_diagnostic_handler_failure_does_not_change_generation_result(monkeypatch):
    monkeypatch.setattr(observability.structured_logger, "info", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    observability.log_technical_event("info", "AI_PROVIDER_ATTEMPT_FINISHED", run_id="run")


def test_live_subscription_terminal_error_is_linked_to_run_without_claiming_stop(monkeypatch, caplog):
    manager = generation_tasks.GenerationTaskManager()
    monkeypatch.setattr(generation_routes, "generation_task_manager", manager)
    async def worker(publish, _cancel):
        publish(generation_tasks._event("error", code="AI_ERROR", message="safe", requestId="corr"))
    async def consume():
        queue = manager.start("run", worker, request_id="corr")
        response = generation_routes._generation_streaming_response(
            run_id="run", queue=queue, meta_event=generation_tasks._event("snapshot", generationRunId="run"),
            subscription_type="reconnect", correlation_id="corr")
        return [json.loads(part) async for part in response.body_iterator]
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        events = asyncio.run(consume())
    assert [event["type"] for event in events] == ["snapshot", "error"]
    diagnostics = [event for event in _events(caplog, "GENERATION_SUBSCRIPTION_TERMINAL_ERROR")]
    assert len(diagnostics) == 1 and diagnostics[0]["run_id"] == "run"
    closed, = _events(caplog, "GENERATION_SUBSCRIPTION_CLOSED")
    assert closed["close_reason"] == "terminal_error"
    assert closed["correlation_id"] == "corr"


def test_subscription_does_not_label_server_error_as_connection_close(caplog):
    class BrokenQueue:
        async def get(self):
            raise RuntimeError("private queue failure")
    async def consume():
        response = generation_routes._generation_streaming_response(
            run_id="run", queue=BrokenQueue(), meta_event=generation_tasks._event("meta"))
        return [part async for part in response.body_iterator]
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        with pytest.raises(RuntimeError):
            asyncio.run(consume())
    closed, = _events(caplog, "GENERATION_SUBSCRIPTION_CLOSED")
    assert closed["close_reason"] == "unknown"
    assert "private queue failure" not in caplog.text


def test_failed_development_diagnostic_does_not_replace_provider_error(monkeypatch, caplog):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    original_error = APIConnectionError(message="private provider details", request=request)
    monkeypatch.setattr(groq_diagnostics, "settings", replace(groq_diagnostics.settings,
                       app_env="development", groq_debug_errors=True))
    monkeypatch.setattr(logging.getLogger("velorian"), "error", lambda *_: (_ for _ in ()).throw(OSError("log unavailable")))
    class Completions:
        async def create(self, **_options):
            raise original_error
    model = chat_providers.ChatModelSpec("m", "M", "M", "groq", "provider-model")
    providers = chat_providers.ChatProviders(SimpleNamespace(chat=SimpleNamespace(completions=Completions())), None, 5)
    async def consume():
        return [part async for part in chat_providers._stream_ai_deltas(
            [], "user", "conversation", False, model, providers=providers,
            task_type="chat", prompt_version="chat:v1", correlation_id="corr", run_id="run")]
    with pytest.raises(APIConnectionError) as caught:
        asyncio.run(consume())
    assert caught.value is original_error
    api_error, = _events(caplog, "GROQ_API_ERROR")
    assert api_error["run_id"] == "run"


def test_failed_compact_retry_diagnostic_does_not_change_retry(monkeypatch):
    monkeypatch.setattr(groq_diagnostics, "settings", replace(groq_diagnostics.settings,
                       app_env="development", groq_debug_errors=True))
    logger = logging.getLogger("velorian")
    monkeypatch.setattr(logger, "warning", lambda *_: (_ for _ in ()).throw(OSError("log unavailable")))
    monkeypatch.setattr(logger, "log", lambda *_: (_ for _ in ()).throw(OSError("log unavailable")))
    error = APIConnectionError(message="private provider details", request=httpx.Request("POST", "https://api.groq.com"))
    groq_diagnostics.log_compact_fallback_started(logger, correlation_id="corr", error=error,
        full_request_options={"messages": []}, compact_request_options={"messages": []}, reason="retry")
    groq_diagnostics.log_compact_fallback_result(logger, correlation_id="corr", result="success", latency_ms=1)


def test_usage_logger_failure_does_not_skip_provider_or_usage_persistence(client, monkeypatch):
    with SessionLocal() as db:
        user = User(login="diagnostic-log-fault", email="diagnostic-log-fault@example.test",
                    password_hash=hash_password("test-password"))
        db.add(user)
        db.flush()
        conversation = Conversation(user_id=user.id, title="Log fault")
        db.add(conversation)
        db.commit()
        user_id, conversation_id = user.id, conversation.id
    class Completions:
        calls = 0
        async def create(self, **_options):
            self.calls += 1
            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"), finish_reason="stop")],
                                      usage=SimpleNamespace(prompt_tokens=2, completion_tokens=1))
            return chunks()
    completions = Completions()
    monkeypatch.setattr(ai_usage.ai_usage_logger, "info", lambda *_: (_ for _ in ()).throw(OSError("log unavailable")))
    model = chat_providers.ChatModelSpec("m", "M", "M", "groq", "provider-model")
    providers = chat_providers.ChatProviders(SimpleNamespace(chat=SimpleNamespace(completions=completions)), None, 5)
    async def consume():
        parts = [part async for part in chat_providers._stream_ai_deltas(
            [], user_id, conversation_id, False, model, providers=providers,
            task_type="chat", prompt_version="chat:v1", correlation_id="log-fault", run_id="run")]
        await observability.drain_observability_writes()
        return parts
    assert asyncio.run(consume()) == ["answer"]
    assert completions.calls == 1
    with SessionLocal() as db:
        events = list(db.scalars(select(AIUsageEvent).where(AIUsageEvent.correlation_id == "log-fault")))
    assert len(events) == 1 and events[0].output_tokens == 1


def test_post_provider_processing_error_is_not_reported_as_provider_failure(authenticated_client, monkeypatch, caplog):
    ids = _seed_generation(authenticated_client)
    class Completions:
        calls = 0
        async def create(self, **_options):
            self.calls += 1
            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"), finish_reason="stop")], usage=None)
            return chunks()
    completions = Completions()
    monkeypatch.setattr(chat_providers, "client", SimpleNamespace(chat=SimpleNamespace(completions=completions)))
    monkeypatch.setattr(generation_worker, "extract_generated_files", lambda *_: (_ for _ in ()).throw(RuntimeError("private extraction detail")))
    events = _run_worker(ids)
    assert completions.calls == 1 and events[-1]["type"] == "error"
    diagnostics = [json.loads(record.getMessage()) for record in caplog.records
                   if record.name == "velorian.observability" and record.getMessage().startswith("{")]
    linked = [event for event in diagnostics if event.get("run_id") == ids["run_id"]]
    assert any(event["event"] == "GENERATION_RESPONSE_PROCESSING_FAILED"
               and event["error_stage"] == "response_processing" for event in linked)
    assert not any(event["event"] == "AI_REQUEST_FAILED" for event in linked)
    assert "private extraction detail" not in caplog.text
