from __future__ import annotations

import asyncio
import inspect
import logging
import sys
from contextlib import aclosing
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from groq import APIConnectionError, APIStatusError, APITimeoutError, AsyncGroq, RateLimitError

from app.providers import paid_calls, call_diagnostics
from app.documents.io_tasks import drain_task
from app.providers.ai_usage import AIInteractionStatus, AITaskType, _first_token_value, _log_ai_usage_async as _log_ai_usage, _normalize_ai_usage, _safe_usage_log, ai_usage_logger
from app.chat.branch_summaries import BRANCH_SUMMARY_CONTEXT_PREFIX
from app.chat.chat_context import STRUCTURED_MEMORY_CONTEXT_PREFIX
from app.core.config import settings
from app.core.errors import AppError
from app.providers.groq_diagnostics import log_compact_fallback_result, log_groq_api_error, provider_request_id
from app.core.observability import log_technical_event
from app.core.diagnostic_context import attempt_usage_id, diagnostic_attempt_stream
from app.knowledge.rag import estimate_tokens

if TYPE_CHECKING:
	from google.genai.client import AsyncClient


logger = logging.getLogger("velorian")
client = AsyncGroq(
	api_key=settings.groq_api_key,
	timeout=90.0,
	max_retries=0,  # Every retry must acquire its own durable reservation.
) if settings.groq_api_key else None
gemini_client = genai.Client(api_key=settings.gemini_api_key, http_options=genai_types.HttpOptions(
	retry_options=genai_types.HttpRetryOptions(attempts=1))).aio if settings.gemini_api_key else None


@dataclass(frozen=True)
class ChatModelSpec:
	id: str
	name: str
	description: str
	provider: Literal["groq", "gemini"]
	provider_model: str
	badge: str | None = None


@dataclass
class ProviderUsageState:
	cancelled_status: AIInteractionStatus = "cancelled"
	diagnostic_error_code: str | None = None
	finish_reason_raw: str | None = None
	finish_reason: str = "unknown"
	input_tokens: int | None = None
	cached_tokens: int | None = None
	output_tokens: int | None = None
	output_limit: int | None = None
	provider_error_type: str | None = None
	usage_event_id: str | None = None
	prompt_block_reason_raw: str | None = None
	prompt_block_reason: str | None = None


_GROQ_FINISH_REASONS = {
	"stop": "stop", "length": "output_limit", "content_filter": "safety",
	"tool_calls": "tool_call", "function_call": "tool_call",
}
_GEMINI_FINISH_REASONS = {
	"STOP": "stop", "MAX_TOKENS": "output_limit", "CONTINUATION": "output_limit",
	"SAFETY": "safety", "RECITATION": "safety", "BLOCKLIST": "safety",
	"PROHIBITED_CONTENT": "safety", "SPII": "safety", "IMAGE_SAFETY": "safety",
	"IMAGE_PROHIBITED_CONTENT": "safety", "IMAGE_RECITATION": "safety",
	"MALFORMED_FUNCTION_CALL": "tool_call", "UNEXPECTED_TOOL_CALL": "tool_call",
	"TOO_MANY_TOOL_CALLS": "tool_call", "OTHER": "other", "LANGUAGE": "other",
	"NO_IMAGE": "other", "IMAGE_OTHER": "other",
	"MALFORMED_RESPONSE": "other", "FINISH_REASON_UNSPECIFIED": "unknown",
}
_GEMINI_PROMPT_BLOCK_REASONS = {
	"SAFETY": "safety", "BLOCKLIST": "safety", "PROHIBITED_CONTENT": "safety",
	"IMAGE_SAFETY": "safety", "MODEL_ARMOR": "safety", "JAILBREAK": "safety",
	"OTHER": "other",
}


def _finish_reason(value: object, provider: str) -> tuple[str | None, str]:
	if value is None:
		return None, "unknown"
	raw = getattr(value, "value", value)
	allowed = _GROQ_FINISH_REASONS if provider == "groq" else _GEMINI_FINISH_REASONS
	if not isinstance(raw, str) or raw not in allowed:
		return None, "unknown"
	return raw, allowed[raw]


def _prompt_block_reason(value: object) -> tuple[str | None, str | None]:
	raw = getattr(value, "value", value)
	if not isinstance(raw, str) or raw not in _GEMINI_PROMPT_BLOCK_REASONS:
		return None, None
	return raw, _GEMINI_PROMPT_BLOCK_REASONS[raw]


def _record_provider_attempt(
	*, run_id: str | None, correlation_id: str | None, model: ChatModelSpec,
	attempt: str, task_type: AITaskType, status: AIInteractionStatus,
	usage: dict[str, int | None] | None, output_limit: int | None,
	finish_raw: str | None, finish_reason: str, usage_event_id: str,
	latency_ms: float, error_type: str | None, usage_state: ProviderUsageState | None,
	prompt_block_raw: str | None = None, prompt_block_reason: str | None = None,
	observation: call_diagnostics.Attempt | None = None,
) -> None:
	if usage_state is not None:
		usage_state.finish_reason_raw = finish_raw
		usage_state.finish_reason = finish_reason
		usage_state.input_tokens = usage.get("input_tokens") if usage else None
		usage_state.cached_tokens = usage.get("cached_tokens") if usage else None
		usage_state.output_tokens = usage.get("output_tokens") if usage else None
		usage_state.output_limit = output_limit
		usage_state.provider_error_type = error_type
		usage_state.usage_event_id = usage_event_id
		usage_state.prompt_block_reason_raw = prompt_block_raw
		usage_state.prompt_block_reason = prompt_block_reason
	if run_id is None and observation is not None:
		observation.stream_finished(status,usage,finish_reason,finish_raw,getattr(usage_state,'diagnostic_error_code',None))
	elif run_id is not None:
		log_technical_event(
			"info" if status == "success" else "warning", "AI_PROVIDER_ATTEMPT_FINISHED",
			run_id=run_id, correlation_id=correlation_id, provider=model.provider,
			model=model.provider_model, task_type=task_type, attempt=attempt, status=status,
			output_limit=output_limit, finish_reason_raw=finish_raw, finish_reason=finish_reason,
			input_tokens=usage.get("input_tokens") if usage else None,
			cached_tokens=usage.get("cached_tokens") if usage else None,
			output_tokens=usage.get("output_tokens") if usage else None,
			latency_ms=round(latency_ms, 2), exception_type=error_type,
			usage_event_id=usage_event_id,
			prompt_block_reason_raw=prompt_block_raw,
			prompt_block_reason=prompt_block_reason,
			error_code=getattr(usage_state,'diagnostic_error_code',None) or (observation.code if observation else None),
			**(observation.fields() if observation else {}),
		)


def _chat_model_specs() -> dict[str, ChatModelSpec]:
	return {
		"gpt-oss-120b": ChatModelSpec(
			id="gpt-oss-120b",
			name="GPT-OSS 120B",
			description="Лучший баланс качества и скорости",
			provider="groq",
			provider_model=settings.groq_model,
		),
		"qwen-3.8": ChatModelSpec(
			id="qwen-3.8",
			name="Qwen 3.8",
			description="Рассуждения, код и работа с изображениями",
			provider="groq",
			provider_model=settings.groq_qwen_model,
			badge="Vision",
		),
		"gemini-3.8-flash": ChatModelSpec(
			id="gemini-3.8-flash",
			name="Gemini 3.8 Flash",
			description="Быстрые ответы и большой контекст",
			provider="gemini",
			provider_model=settings.gemini_model,
			badge="Google",
		),
	}


@dataclass(frozen=True)
class ChatProviders:
	groq: AsyncGroq | None
	gemini: AsyncClient | None
	timeout: float

	def model_available(self, model: ChatModelSpec) -> bool:
		return self.groq is not None if model.provider == "groq" else self.gemini is not None

	def default_model_id(self) -> str:
		models = _chat_model_specs()
		configured = models.get(settings.default_chat_model)
		if configured is not None and self.model_available(configured):
			return configured.id
		return next((model.id for model in models.values() if self.model_available(model)), "gpt-oss-120b")

	def resolve_model(self, model_id: str | None) -> ChatModelSpec:
		models = _chat_model_specs()
		resolved = models.get((model_id or "").strip() or self.default_model_id())
		if resolved is None:
			raise AppError(422, "AI_MODEL_INVALID", "Выбрана неизвестная AI-модель")
		if not self.model_available(resolved):
			raise AppError(503, "AI_MODEL_UNAVAILABLE", "Выбранная AI-модель не настроена на сервере")
		return resolved

	def chat_completion_options(
		self,
		messages: list[dict[str, str]],
		user_id: str,
		web_search: bool,
		model: ChatModelSpec,
	) -> dict:
		options = {
			"model": model.provider_model,
			"messages": messages,
			"stream": True,
			"max_completion_tokens": settings.max_output_tokens,
			"user": user_id,
			"timeout": self.timeout,
		}
		if web_search:
			options["tools"] = [{"type": "browser_search"}]
		if _supports_stream_options(self.groq.chat.completions.create):
			options["stream_options"] = {"include_usage": True}
		return options


def _supports_stream_options(create) -> bool:
	try:
		return "stream_options" in inspect.signature(create).parameters
	except (TypeError, ValueError):
		return False


def _provider_status_code(error: Exception) -> int | None:
	status_code = getattr(error, "status_code", None)
	if status_code is None and isinstance(error, genai_errors.APIError):
		status_code = getattr(error, "code", None)
	if status_code is None:
		status_code = getattr(getattr(error, "response", None), "status_code", None)
	try:
		return int(status_code) if status_code is not None else None
	except (TypeError, ValueError):
		return None


def _safe_ai_error(error: Exception) -> tuple[str, str]:
	if isinstance(error, RateLimitError):
		return "AI_RATE_LIMITED", "AI-сервис временно перегружен. Повторите запрос позже."
	if isinstance(error, APITimeoutError):
		return "AI_TIMEOUT", "AI-сервис не успел ответить вовремя."
	if isinstance(error, APIConnectionError):
		return "AI_UNAVAILABLE", "Не удалось подключиться к AI-сервису."
	if isinstance(error, APIStatusError):
		if error.status_code in {401, 403}:
			return "AI_AUTH_ERROR", "AI-сервис настроен неверно."
		if error.status_code == 404:
			return "AI_MODEL_UNAVAILABLE", "Выбранная AI-модель недоступна."
		if error.status_code in {400, 413, 422}:
			return "AI_BAD_REQUEST", "AI-сервис отклонил запрос. Возможно, превышен контекст."
		if error.status_code >= 500:
			return "AI_SERVICE_ERROR", "AI-сервис временно недоступен. Повторите запрос позже."
	if isinstance(error, genai_errors.APIError):
		status_code = _provider_status_code(error) or 0
		if status_code == 429:
			return "AI_RATE_LIMITED", "AI-сервис временно перегружен. Повторите запрос позже."
		if status_code in {401, 403}:
			return "AI_AUTH_ERROR", "AI-сервис настроен неверно."
		if status_code == 404:
			return "AI_MODEL_UNAVAILABLE", "Выбранная AI-модель недоступна."
		if status_code in {400, 413, 422}:
			return "AI_BAD_REQUEST", "AI-сервис отклонил запрос. Возможно, превышен контекст."
		if status_code >= 500:
			return "AI_SERVICE_ERROR", "AI-сервис временно недоступен. Повторите запрос позже."
	return "AI_ERROR", "Не удалось получить ответ AI-сервиса."


def _log_final_ai_context(
	messages: list[dict[str, str]],
	model: ChatModelSpec,
	*,
	correlation_id: str | None,
	task_type: AITaskType,
	attempt: str,
	run_id: str | None = None,
	output_limit: int | None = None,
) -> None:
	current_user_index = next(
		(index for index in range(len(messages) - 1, -1, -1) if messages[index].get("role") == "user"),
		None,
	)
	system_tokens = 0
	summary_tokens = 0
	memory_tokens = 0
	history_tokens = 0
	user_tokens = 0
	for index, message in enumerate(messages):
		content = message.get("content") or ""
		tokens = estimate_tokens(content)
		if message.get("role") == "system":
			if content.startswith(BRANCH_SUMMARY_CONTEXT_PREFIX):
				summary_tokens += tokens
			elif content.startswith(STRUCTURED_MEMORY_CONTEXT_PREFIX):
				memory_tokens += tokens
			else:
				system_tokens += tokens
		elif index == current_user_index:
			user_tokens += tokens
		else:
			history_tokens += tokens
	input_tokens = system_tokens + summary_tokens + memory_tokens + history_tokens + user_tokens
	_safe_usage_log("info",
		"AI final context correlation_id=%s attempt=%s provider=%s model=%s purpose=chat task_type=%s "
		"message_count=%s summary_present=%s system_tokens=%s summary_tokens=%s memory_tokens=%s history_tokens=%s "
		"user_tokens=%s input_tokens=%s context_budget=%s history_budget=%s max_output_tokens=%s",
		correlation_id or "none",
		attempt,
		model.provider,
		model.provider_model,
		task_type,
		len(messages),
		str(summary_tokens > 0).lower(),
		system_tokens,
		summary_tokens,
		memory_tokens,
		history_tokens,
		user_tokens,
		input_tokens,
		settings.chat_context_budget,
		settings.history_token_budget,
		settings.max_output_tokens,
	)
	log_technical_event(
		"info",
		"AI_FINAL_CONTEXT",
		correlation_id=correlation_id,
		run_id=run_id,
		output_limit=output_limit,
		purpose="chat",
		provider=model.provider,
		model=model.provider_model,
		task_type=task_type,
		attempt=attempt,
		status="prepared",
		message_count=len(messages),
		system_tokens=system_tokens,
		summary_tokens=summary_tokens,
		memory_tokens=memory_tokens,
		history_tokens=history_tokens,
		user_tokens=user_tokens,
		input_tokens=input_tokens,
	)


class _GroqResponseBody(httpx.AsyncByteStream):
	def __init__(self, source: httpx.AsyncByteStream):
		self.source = source
		self.close_task: asyncio.Task | None = None

	async def __aiter__(self):
		async for data in self.source:
			yield data

	async def aclose(self) -> None:
		# HTTPX marks Response.is_closed before awaiting the body's close.
		# Protect that automatic EOF close too: a later SDK close would skip it.
		if self.close_task is None:
			self.close_task = asyncio.create_task(self.source.aclose())
		await drain_task(self.close_task)


async def _close_groq_response(stream, primary_error: BaseException | None) -> None:
	# Groq 1.6 exposes async close(); local async iterators may expose aclose().
	close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
	if close is None:
		return
	try:
		# One owned task, drained even through repeated asyncio/AnyIO cancellation.
		await drain_task(asyncio.create_task(close()))
	except (Exception, asyncio.CancelledError) as error:
		if not isinstance(error, asyncio.CancelledError):
			log_technical_event("warning", "GROQ_STREAM_CLOSE_FAILED", exception_type=type(error).__name__)
		if primary_error is None or (
			isinstance(error, asyncio.CancelledError) and isinstance(primary_error, GeneratorExit)
		):
			raise
		# Cleanup cannot replace the original provider error, cancellation or exit.


@diagnostic_attempt_stream
async def _stream_groq_deltas(
	messages: list[dict[str, str]],
	user_id: str,
	conversation_id: str,
	web_search: bool,
	model: ChatModelSpec,
	*,
	providers: ChatProviders,
	task_type: AITaskType,
	prompt_version: str,
	correlation_id: str | None = None,
	attempt: str = "full",
	usage_state: ProviderUsageState | None = None,
	run_id: str | None = None,
) -> AsyncIterator[str]:
	kwargs = providers.chat_completion_options(messages, user_id, web_search, model)
	started = time.perf_counter()
	usage_event_id = attempt_usage_id()
	usage = None
	status: AIInteractionStatus = "error"
	stream_provider_request_id = None
	finish_raw = None
	finish_normalized = "unknown"
	error_type = None
	permit, observation = await paid_calls.admitted(options=kwargs, user_id=user_id, correlation_id=correlation_id,
		purpose=task_type, event_id=usage_event_id, attempt=attempt)
	stream = None
	try:
		_log_final_ai_context(
			messages,
			model,
			correlation_id=correlation_id,
			task_type=task_type,
			attempt=attempt,
			run_id=run_id,
			output_limit=kwargs["max_completion_tokens"],
		)
		observation.start()
		stream = await providers.groq.chat.completions.create(**kwargs)
		response = getattr(stream, "response", None)
		if isinstance(response, httpx.Response) and isinstance(response.stream, httpx.AsyncByteStream):
			response.stream = _GroqResponseBody(response.stream)
		if isinstance(response,httpx.Response):observation.confirmed('http_response')
		if permit is not None:
			await paid_calls.budget_db(lambda: permit.ledger.mark_sent(permit.key))
		stream_provider_request_id = provider_request_id(stream)
		async for chunk in stream:
			observation.confirmed('sdk_chunk')
			chunk_usage = _normalize_ai_usage(chunk)
			if chunk_usage is not None:
				usage = chunk_usage
			if chunk.choices:
				raw, normalized = _finish_reason(getattr(chunk.choices[0], "finish_reason", None), "groq")
				if raw is not None:
					finish_raw, finish_normalized = raw, normalized
			delta = chunk.choices[0].delta.content if chunk.choices else None
			if delta:
				observation.content(delta)
				yield delta
		status = "success"
	except (asyncio.CancelledError, GeneratorExit):
		status = usage_state.cancelled_status if usage_state is not None else "cancelled"
		raise
	except (APIStatusError, APIConnectionError, APITimeoutError) as error:
		error_type = type(error).__name__
		latency_ms = (time.perf_counter() - started) * 1000
		log_groq_api_error(
			logger,
			error,
			purpose="chat",
			task_type=task_type,
			provider="groq",
			model=model.provider_model,
			latency_ms=latency_ms,
			request_options=kwargs,
			correlation_id=correlation_id,
			attempt=attempt,
			run_id=run_id,
		)
		if attempt == "compact" and correlation_id is not None:
			log_compact_fallback_result(
				logger,
				correlation_id=correlation_id,
				result="error",
				latency_ms=latency_ms,
				error=error,
			)
		raise
	except Exception as error:
		error_type = type(error).__name__
		if attempt == "compact" and correlation_id is not None:
			log_compact_fallback_result(
				logger,
				correlation_id=correlation_id,
				result="error",
				latency_ms=(time.perf_counter() - started) * 1000,
				error=error,
			)
		raise
	finally:
		observation.terminal(status,sys.exception())
		try:
			if stream is not None:
				await _close_groq_response(stream, sys.exception())
		finally:
			try:
				await paid_calls.finish(permit, usage if status == "success" else None)
			finally:
				latency_ms = (time.perf_counter() - started) * 1000
				_record_provider_attempt(run_id=run_id, correlation_id=correlation_id, model=model,
					attempt=attempt, task_type=task_type, status=status, usage=usage,
					output_limit=kwargs["max_completion_tokens"], finish_raw=finish_raw,
					finish_reason=finish_normalized, usage_event_id=usage_event_id,
					latency_ms=latency_ms, error_type=error_type, usage_state=usage_state,observation=observation)
				await _log_ai_usage(
					usage,
					purpose="chat",
					task_type=task_type,
					provider=model.provider,
					model=model.provider_model,
					prompt_version=prompt_version,
					reasoning_effort=None,
					status=status,
					latency_ms=latency_ms,
					event_id=usage_event_id,
					user_id=user_id,
					conversation_id=conversation_id,
					correlation_id=correlation_id,
					defer_persistence=True,
				)
				if status == "success" and attempt == "compact" and correlation_id is not None:
					log_compact_fallback_result(
						logger,
						correlation_id=correlation_id,
						result="success",
						latency_ms=latency_ms,
						provider_request_id_value=stream_provider_request_id,
					)


def _gemini_request_parts(
	messages: list[dict[str, str]],
	web_search: bool,
) -> tuple[list[genai_types.Content], genai_types.GenerateContentConfig]:
	system_instruction = "\n\n".join(
		message["content"] for message in messages if message.get("role") == "system" and message.get("content")
	)
	contents = [
		genai_types.Content(
			role="model" if message.get("role") == "assistant" else "user",
			parts=[genai_types.Part.from_text(text=message.get("content") or "")],
		)
		for message in messages
		if message.get("role") in {"user", "assistant"}
	]
	tools = [genai_types.Tool(google_search=genai_types.GoogleSearch())] if web_search else None
	config = genai_types.GenerateContentConfig(
		system_instruction=system_instruction or None,
		max_output_tokens=settings.max_output_tokens,
		tools=tools,
	)
	return contents, config


def _gemini_usage(value) -> dict[str, int | None] | None:
	usage = getattr(value, "usage_metadata", None)
	if usage is None:
		return None
	return {
		"input_tokens": _first_token_value(getattr(usage, "prompt_token_count", None)),
		"cached_tokens": _first_token_value(getattr(usage, "cached_content_token_count", None)),
		"output_tokens": _first_token_value(getattr(usage, "candidates_token_count", None)),
	}


@diagnostic_attempt_stream
async def _stream_gemini_deltas(
	messages: list[dict[str, str]],
	user_id: str,
	conversation_id: str,
	web_search: bool,
	model: ChatModelSpec,
	*,
	providers: ChatProviders,
	task_type: AITaskType,
	prompt_version: str,
	correlation_id: str | None = None,
	usage_state: ProviderUsageState | None = None,
	run_id: str | None = None,
	attempt: str = "full",
) -> AsyncIterator[str]:
	if providers.gemini is None:
		raise AppError(503, "AI_MODEL_UNAVAILABLE", "Gemini не настроена на сервере")
	contents, config = _gemini_request_parts(messages, web_search)
	started = time.perf_counter()
	usage_event_id = attempt_usage_id()
	usage = None
	budget_usage = None
	status: AIInteractionStatus = "error"
	finish_raw = None
	finish_normalized = "unknown"
	prompt_block_raw = None
	prompt_block_normalized = None
	error_type = None
	permit, observation = await paid_calls.admitted(options={"model": model.provider_model, "messages": messages,
		"max_output_tokens": settings.max_output_tokens, "tools": web_search}, provider="gemini",
		user_id=user_id, correlation_id=correlation_id, purpose=task_type,
		event_id=usage_event_id, attempt=attempt)
	try:
		observation.start()
		stream = await providers.gemini.models.generate_content_stream(
			model=model.provider_model,
			contents=contents,
			config=config,
		)
		if permit is not None:
			await paid_calls.budget_db(lambda: permit.ledger.mark_sent(permit.key))
		async for chunk in stream:
			observation.confirmed('sdk_chunk')
			chunk_usage = _gemini_usage(chunk)
			if chunk_usage is not None:
				usage = chunk_usage
				budget_usage = dict(chunk_usage)
				thoughts = getattr(getattr(chunk, "usage_metadata", None), "thoughts_token_count", None)
				if isinstance(thoughts, int) and thoughts >= 0 and budget_usage["output_tokens"] is not None:
					budget_usage["output_tokens"] += thoughts
			candidates = getattr(chunk, "candidates", None)
			if candidates:
				raw, normalized = _finish_reason(getattr(candidates[0], "finish_reason", None), "gemini")
				if raw is not None:
					finish_raw, finish_normalized = raw, normalized
			feedback = getattr(chunk, "prompt_feedback", None)
			if feedback is not None:
				raw, normalized = _prompt_block_reason(getattr(feedback, "block_reason", None))
				if raw is not None:
					prompt_block_raw, prompt_block_normalized = raw, normalized
			content = getattr(chunk, "text", None)
			if content:
				observation.content(content)
				yield content
		status = "success"
	except (asyncio.CancelledError, GeneratorExit):
		status = usage_state.cancelled_status if usage_state is not None else "cancelled"
		raise
	except Exception as error:
		error_type = type(error).__name__
		raise
	finally:
		observation.terminal(status,sys.exception())
		try:
			await paid_calls.finish(permit, budget_usage if status == "success" else None)
		finally:
			latency_ms = (time.perf_counter() - started) * 1000
			_record_provider_attempt(run_id=run_id, correlation_id=correlation_id, model=model,
				attempt=attempt, task_type=task_type, status=status, usage=usage,
				output_limit=config.max_output_tokens, finish_raw=finish_raw,
				finish_reason=finish_normalized, usage_event_id=usage_event_id,
				latency_ms=latency_ms, error_type=error_type, usage_state=usage_state,
				prompt_block_raw=prompt_block_raw, prompt_block_reason=prompt_block_normalized,observation=observation)
			await _log_ai_usage(
				usage,
				purpose="chat",
				task_type=task_type,
				provider=model.provider,
				model=model.provider_model,
				prompt_version=prompt_version,
				reasoning_effort=None,
				status=status,
				latency_ms=latency_ms,
				event_id=usage_event_id,
				user_id=user_id,
				conversation_id=conversation_id,
				correlation_id=correlation_id,
				defer_persistence=True,
			)


async def _stream_ai_deltas(
	messages: list[dict[str, str]],
	user_id: str,
	conversation_id: str,
	web_search: bool,
	model: ChatModelSpec,
	*,
	providers: ChatProviders,
	task_type: AITaskType,
	prompt_version: str,
	correlation_id: str | None = None,
	attempt: str = "full",
	usage_state: ProviderUsageState | None = None,
	run_id: str | None = None,
) -> AsyncIterator[str]:
	if model.provider == "gemini":
		async with aclosing(_stream_gemini_deltas(
			messages,
			user_id,
			conversation_id,
			web_search,
			model,
			providers=providers,
			task_type=task_type,
			prompt_version=prompt_version,
			correlation_id=correlation_id,
			usage_state=usage_state,
			run_id=run_id,
			attempt=attempt,
		)) as stream:
			async for delta in stream:
				yield delta
		return
	async with aclosing(_stream_groq_deltas(
		messages,
		user_id,
		conversation_id,
		web_search,
		model,
		providers=providers,
		task_type=task_type,
		prompt_version=prompt_version,
		correlation_id=correlation_id,
		attempt=attempt,
		usage_state=usage_state,
		run_id=run_id,
	)) as stream:
		async for delta in stream:
			yield delta


def _chat_providers() -> ChatProviders:
	return ChatProviders(groq=client, gemini=gemini_client, timeout=settings.generation_total_timeout_seconds)
