import json
import logging
from dataclasses import replace
from datetime import datetime

import httpx
import pytest
from groq import APIConnectionError, APIStatusError, APITimeoutError, RateLimitError

from app.providers import groq_diagnostics

pytestmark = pytest.mark.usefixtures("synthetic_event_policy")


def _enable_debug(monkeypatch, *, app_env: str = "development") -> None:
	monkeypatch.setattr(
		groq_diagnostics,
		"settings",
		replace(groq_diagnostics.settings, app_env=app_env, groq_debug_errors=True),
	)


def _diagnostic(caplog, event: str = "GROQ_API_ERROR") -> dict:
	return next(
		json.loads(record.getMessage())
		for record in reversed(caplog.records)
		if record.name == "velorian" and record.getMessage().startswith("{")
		and json.loads(record.getMessage()).get("event") == event
	)


def test_logs_safe_413_diagnostics_with_confirmed_tpm_details(monkeypatch, caplog):
	_enable_debug(monkeypatch)
	request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
	response = httpx.Response(413, request=request, headers={
		"x-request-id": "provider-request-413",
		"retry-after": "2",
		"x-ratelimit-limit-tokens": "6000",
		"x-ratelimit-remaining-tokens": "120",
		"x-ratelimit-reset-tokens": "1.75s",
	})
	error = APIStatusError(
		"unsafe SDK wrapper gsk_sdk_secret",
		response=response,
		body={"error": {
			"message": (
				"Request too large in organization org_sensitive on tokens per minute (TPM): "
				"Limit: 6000, Requested: 7123, Used: 400; content: 'private echoed prompt'; "
				"Authorization: Bearer gsk_provider_secret"
			),
			"type": "tokens",
			"code": "rate_limit_exceeded",
		}},
	)
	request_options = {
		"model": "test-model",
		"messages": [
			{"role": "system", "content": "private system prompt"},
			{"role": "user", "content": "private user message"},
		],
		"max_completion_tokens": 4096,
		"stream": True,
	}

	with caplog.at_level(logging.ERROR, logger="velorian"):
		groq_diagnostics.log_groq_api_error(
			logging.getLogger("velorian"),
			error,
			purpose="chat",
			task_type="chat",
			provider="groq",
			model="test-model",
			latency_ms=123.456,
			request_options=request_options,
			correlation_id="local-correlation",
			attempt="full",
		)

	diagnostic = _diagnostic(caplog)
	assert diagnostic["http_status"] == 413
	assert diagnostic["error_type"] == "tokens"
	assert diagnostic["error_code"] == "rate_limit_exceeded"
	assert diagnostic["provider_request_id"] == "provider-request-413"
	assert diagnostic["constraint_type"] == "TPM"
	assert diagnostic["limit"] == "6000"
	assert diagnostic["requested"] == "7123"
	assert diagnostic["used"] == "400"
	assert diagnostic["max_output_tokens"] == 4096
	assert diagnostic["message_count"] == 2
	assert diagnostic["input_tokens_estimate"] > 0
	assert diagnostic["request_payload_bytes"] == groq_diagnostics.serialized_request_size(request_options)
	assert diagnostic["context_budget"] == groq_diagnostics.settings.chat_context_budget
	assert diagnostic["history_budget"] == groq_diagnostics.settings.history_token_budget
	assert diagnostic["retry-after"] == "2"
	assert diagnostic["x-ratelimit-limit-tokens"] == "6000"
	assert diagnostic["x-ratelimit-remaining-tokens"] == "120"
	assert diagnostic["x-ratelimit-reset-tokens"] == "1.75s"
	assert "private echoed prompt" not in caplog.text
	assert "private system prompt" not in caplog.text
	assert "private user message" not in caplog.text
	assert "org_sensitive" not in caplog.text
	assert "gsk_provider_secret" not in caplog.text
	assert "gsk_sdk_secret" not in caplog.text


def test_logs_429_structured_error_and_rate_limit_headers(monkeypatch, caplog):
	_enable_debug(monkeypatch)
	request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
	response = httpx.Response(429, request=request, headers={
		"x-request-id": "provider-request-429",
		"retry-after": "5",
		"x-ratelimit-limit-tokens": "10000",
		"x-ratelimit-remaining-tokens": "0",
		"x-ratelimit-reset-tokens": "5s",
	})
	error = RateLimitError(
		"rate limited",
		response=response,
		body={"error": {
			"message": "Token rate limit reached",
			"type": "rate_limit_error",
			"code": "rate_limit_exceeded",
		}},
	)

	with caplog.at_level(logging.ERROR, logger="velorian"):
		groq_diagnostics.log_groq_api_error(
			logging.getLogger("velorian"),
			error,
			purpose="memory_extraction",
			task_type="memory",
			provider="groq",
			model="test-model",
			latency_ms=50,
			request_options={"messages": [], "max_completion_tokens": 1024},
		)

	diagnostic = _diagnostic(caplog)
	assert diagnostic["http_status"] == 429
	assert diagnostic["error_message"] == "Token rate limit reached"
	assert diagnostic["error_type"] == "rate_limit_error"
	assert diagnostic["error_code"] == "rate_limit_exceeded"
	assert diagnostic["provider_request_id"] == "provider-request-429"
	assert diagnostic["retry-after"] == "5"
	assert diagnostic["x-ratelimit-remaining-tokens"] == "0"
	assert "input_tokens_estimate" not in diagnostic


def test_logs_connection_and_timeout_without_a_response(monkeypatch, caplog):
	_enable_debug(monkeypatch)
	request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
	errors = [
		APIConnectionError(message="Connection failed; Authorization: Bearer connection_secret", request=request),
		APITimeoutError(request),
	]

	with caplog.at_level(logging.ERROR, logger="velorian"):
		for error in errors:
			groq_diagnostics.log_groq_api_error(
				logging.getLogger("velorian"),
				error,
				purpose="chat",
				task_type="chat",
				provider="groq",
				model="test-model",
				latency_ms=90,
				request_options={"messages": []},
			)

	diagnostics = [
		json.loads(record.getMessage())
		for record in caplog.records
		if record.name == "velorian" and record.getMessage().startswith("{")
	]
	assert [item["exception_type"] for item in diagnostics] == ["APIConnectionError", "APITimeoutError"]
	assert all(item["http_status"] is None for item in diagnostics)
	assert diagnostics[0]["error_message"] == "Connection failed; Authorization=[redacted]"
	assert diagnostics[1]["error_message"] == "Request timed out."
	assert "connection_secret" not in caplog.text


@pytest.mark.parametrize(("app_env", "debug"), [
	("production", True),
	("production", False),
	("test", True),
	("staging", True),
	("development", False),
])
@pytest.mark.parametrize(("error_kind", "status", "error_code"), [
	("connection", "error", "APIConnectionError"),
	("timeout", "error", "APITimeoutError"),
	("status", "413", "rate_limit_exceeded"),
])
def test_detailed_diagnostics_are_disabled_outside_development(
	monkeypatch, caplog, app_env, debug, error_kind, status, error_code,
):
	monkeypatch.setattr(
		groq_diagnostics, "settings",
		replace(groq_diagnostics.settings, app_env=app_env, groq_debug_errors=debug),
	)
	request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions", headers={
		"Authorization": "Bearer gsk_request_secret",
		"Cookie": "session=cookie_secret",
	})
	if error_kind == "connection":
		error = APIConnectionError(message="must not be logged gsk_sdk_secret", request=request)
	elif error_kind == "timeout":
		error = APITimeoutError(request)
	else:
		error = APIStatusError(
			"must not be logged gsk_sdk_secret",
			response=httpx.Response(413, request=request, headers={
				"x-request-id": "private-provider-id", "retry-after": "5",
			}),
			body={"error": {
				"message": "must not be logged; prompt: 'private user prompt'; gsk_provider_secret",
				"type": "tokens",
				"code": "rate_limit_exceeded",
			}},
		)
	options = {"messages": [{"role": "user", "content": "private user prompt"}], "max_completion_tokens": 1024}
	logger = logging.getLogger("velorian")

	with caplog.at_level(logging.ERROR, logger="velorian"):
		groq_diagnostics.log_groq_api_error(
			logger,
			error,
			purpose="chat",
			task_type="chat",
			provider="groq",
			model="test-model",
			latency_ms=1.234,
			request_options=options,
			correlation_id="local-correlation",
			attempt="full",
		)
	# Include warnings so an accidentally enabled fallback diagnostic is visible.
	with caplog.at_level(logging.WARNING, logger="velorian"):
		groq_diagnostics.log_compact_fallback_started(
			logger, correlation_id="local-correlation", error=error,
			full_request_options=options, compact_request_options=options, reason="private reason",
		)
		groq_diagnostics.log_compact_fallback_result(
			logger, correlation_id="local-correlation", result="error", latency_ms=1.234, error=error,
		)

	assert len(caplog.records) == 1
	record = caplog.records[0]
	assert record.name == "velorian.observability"
	assert record.levelno == logging.ERROR
	assert record.exc_info is None
	event = json.loads(record.getMessage())
	assert datetime.fromisoformat(event.pop("timestamp")).tzinfo is not None
	assert event == {
		"event": "GROQ_API_ERROR",
		"level": "ERROR",
		"correlation_id": "local-correlation",
		"purpose": "chat",
		"provider": "groq",
		"model": "test-model",
		"status": status,
		"error_code": error_code,
		"latency_ms": 1.23,
		"task_type": "chat",
		"attempt": "full",
		"error_stage": "provider_stream",
		"exception_type": type(error).__name__,
	}
	for sensitive in (
		"must not be logged", "private user prompt", "private-provider-id", "private reason",
		"gsk_request_secret", "cookie_secret", "gsk_sdk_secret", "gsk_provider_secret",
	):
		assert sensitive not in caplog.text
