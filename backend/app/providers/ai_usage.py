import logging
import asyncio
from functools import partial
import anyio
from typing import Literal
from uuid import uuid4

from app.core.observability import defer_ai_usage_event, log_technical_event, record_ai_usage_event
from app.documents.io_tasks import drain_task

_USAGE_WRITES = anyio.CapacityLimiter(1)


async def _log_ai_usage_async(*args, **kwargs) -> None:
	"""Operational accounting: awaited, cancellation-drained, never dropped on telemetry overflow."""
	from app.core.operational_usage import submit_usage
	deferred = kwargs.get("defer_persistence", False)
	kwargs["defer_persistence"] = False
	# Pending operational tasks retain token scalars, never the provider response/content.
	value = _normalize_ai_usage(args[0]) if args else _normalize_ai_usage(kwargs.pop("value", None))
	from app.core import diagnostic_context as diagnostics
	try:
		context = diagnostics.capture_context()
	except Exception:
		context = None
	async def write():
		with diagnostics.diagnostic_scope(context):
			await drain_task(asyncio.create_task(anyio.to_thread.run_sync(
				partial(_log_ai_usage, value, **kwargs), limiter=_USAGE_WRITES)))
	if deferred:
		await submit_usage(write)
	else:
		await write()


ai_usage_logger = logging.getLogger("uvicorn.error")
AITaskType = Literal["chat", "title", "summary", "memory", "knowledge", "file_generation"]
AIInteractionStatus = Literal["success", "error", "cancelled"]


def _safe_usage_log(level: str, message: str, *args: object) -> None:
	try:
		getattr(ai_usage_logger, level)(message, *args)
	except Exception:
		# The text logger is best effort; the usage event still must be persisted.
		pass


def _usage_value(value, field: str):
	if isinstance(value, dict):
		return value.get(field)
	return getattr(value, field, None)


def _first_token_value(*values: object) -> int | None:
	for value in values:
		if value is None:
			continue
		try:
			return int(value)
		except (TypeError, ValueError):
			return None
	return None


def _normalize_ai_usage(value) -> dict[str, int | None] | None:
	usage = _usage_value(value, "usage")
	if usage is None:
		usage = _usage_value(_usage_value(value, "x_groq"), "usage")
	usage_fields = ("input_tokens", "prompt_tokens", "output_tokens", "completion_tokens")
	if usage is None and any(_usage_value(value, field) is not None for field in usage_fields):
		usage = value
	if usage is None:
		return None
	details = _usage_value(usage, "input_tokens_details") or _usage_value(usage, "prompt_tokens_details")
	return {
		"input_tokens": _first_token_value(
			_usage_value(usage, "input_tokens"),
			_usage_value(usage, "prompt_tokens"),
		),
		"cached_tokens": _first_token_value(
			_usage_value(details, "cached_tokens"),
			_usage_value(usage, "cached_tokens"),
		),
		"output_tokens": _first_token_value(
			_usage_value(usage, "output_tokens"),
			_usage_value(usage, "completion_tokens"),
		),
	}


def _log_ai_usage(
	value,
	*,
	purpose: str,
	task_type: AITaskType,
	provider: str,
	model: str,
	prompt_version: str,
	reasoning_effort: str | None,
	status: AIInteractionStatus,
	latency_ms: float,
	event_id: str | None = None,
	user_id: str | None = None,
	conversation_id: str | None = None,
	correlation_id: str | None = None,
	defer_persistence: bool = False,
) -> None:
	from app.providers.paid_calls import consume_denied_event
	if consume_denied_event(event_id):
		return
	event_id = event_id or str(uuid4())
	usage = _normalize_ai_usage(value)
	reasoning_effort_value = reasoning_effort or "none"
	if usage is None:
		_safe_usage_log("warning",
			"AI usage unavailable purpose=%s task_type=%s provider=%s model=%s prompt_version=%s reasoning_effort=%s status=%s latency_ms=%.2f",
			purpose,
			task_type,
			provider,
			model,
			prompt_version,
			reasoning_effort_value,
			status,
			latency_ms,
		)
	else:
		_safe_usage_log("info",
			"AI usage purpose=%s task_type=%s provider=%s model=%s prompt_version=%s reasoning_effort=%s status=%s latency_ms=%.2f input_tokens=%s cached_tokens=%s output_tokens=%s",
			purpose,
			task_type,
			provider,
			model,
			prompt_version,
			reasoning_effort_value,
			status,
			latency_ms,
			usage["input_tokens"],
			usage["cached_tokens"],
			usage["output_tokens"],
		)
	input_tokens = usage["input_tokens"] if usage is not None else None
	output_tokens = usage["output_tokens"] if usage is not None else None
	cached_tokens = usage["cached_tokens"] if usage is not None else None
	total_tokens = input_tokens + output_tokens if input_tokens is not None and output_tokens is not None else None
	log_technical_event(
		"info" if status == "success" else "warning",
		"AI_USAGE",
		usage_event_id=event_id,
		correlation_id=correlation_id,
		user_id=user_id,
		purpose=purpose,
		task_type=task_type,
		provider=provider,
		model=model,
		prompt_version=prompt_version,
		status=status,
		latency_ms=round(latency_ms, 2),
		input_tokens=input_tokens,
		output_tokens=output_tokens,
		cached_tokens=cached_tokens,
		total_tokens=total_tokens,
	)
	persist = defer_ai_usage_event if defer_persistence else record_ai_usage_event
	try:
		persist(
			event_id=event_id,
			user_id=user_id,
			conversation_id=conversation_id,
			correlation_id=correlation_id,
			purpose=purpose,
			task_type=task_type,
			provider=provider,
			model=model,
			prompt_version=prompt_version,
			reasoning_effort=reasoning_effort,
			status=status,
			input_tokens=input_tokens,
			output_tokens=output_tokens,
			cached_tokens=cached_tokens,
			latency_ms=latency_ms,
		)
	except Exception as error:
		log_technical_event(
			"error",
			"AI_USAGE_PERSIST_FAILED",
			usage_event_id=event_id,
			correlation_id=correlation_id,
			user_id=user_id,
			purpose=purpose,
			provider=provider,
			model=model,
			status="error",
			error_code=type(error).__name__,
		)
