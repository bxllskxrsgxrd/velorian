from __future__ import annotations

from app.core.diagnostic_storage import usage_links

import asyncio
import json
import logging
import hashlib
import sqlite3
import sys
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from prometheus_client import Counter
from sqlalchemy import case, func, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.models import AIUsageEvent, ActivityEvent, utc_now
from app.core.event_contracts import (
	EventPolicy, MAX_EVENT_BYTES, build_event, parse_event,
	sanitize_legacy_event, serialize_event,
)
from app.core.event_catalog import EXCEPTION_NAMES, RUNTIME_LOGGERS
from app.core import diagnostic_context as diagnostics
from app.core.activity_telemetry import activity_snapshot, persist_activity_batch
from app.core.telemetry_metrics import METRICS
from app.core.telemetry_writer import BoundedWriter
from app.core.jsonl_telemetry import JsonlFile, SnapshotQueueHandler
from app.providers.call_diagnostics import usage_recorded


TECHNICAL_EVENTS = Counter("velorian_technical_events_total", "Structured operational events", ["event", "level"])

structured_logger = logging.getLogger("velorian.observability")
structured_logger.setLevel(logging.INFO)

_HANDLER_MARKER = "_velorian_observability_handler"
_sql_writer: BoundedWriter | None = None
_jsonl_writer: BoundedWriter | None = None


def _event_policy() -> EventPolicy:
	# Server configuration and registered route templates only; never request paths or model input.
	app = getattr(sys.modules.get("app.main"), "app", None)
	endpoints = frozenset(route.path for route in getattr(app, "routes", ()) if type(getattr(route, "path", None)) is str)
	return EventPolicy(models=frozenset({settings.groq_model, settings.groq_qwen_model,
		settings.groq_vision_model, settings.gemini_model}), endpoints=endpoints | {"unmatched"})


def diagnostic_id(value: str) -> str:
	# Preserve the API/idempotency value; only diagnostic output is pseudonymized.
	from uuid import UUID
	try:
		return str(UUID(value))
	except (ValueError, TypeError, AttributeError):
		return str(UUID(hex=hashlib.sha256(str(value).encode()).hexdigest()[:32]))


class SafeProductionFormatter(logging.Formatter):
	"""No raw library errors, SQL parameters, URLs, request bodies or tracebacks."""
	def __init__(self, *, pseudonymize_legacy=True):
		super().__init__()
		self.pseudonymize_legacy = pseudonymize_legacy
	def format(self, record):
		level = {10: "DEBUG", 20: "INFO", 30: "WARNING", 40: "ERROR", 50: "CRITICAL"}.get(record.levelno, "ERROR")
		name = record.name if type(record.name) is str and record.name in RUNTIME_LOGGERS else "runtime"
		payload = {"event": "RUNTIME_LOG", "logger": name, "level": level}
		try:
			if record.name == "velorian.observability" and type(record.msg) is str and not record.args:
				if len(record.msg) <= MAX_EVENT_BYTES and len(record.msg.encode("utf-8")) <= MAX_EVENT_BYTES:
					data = json.loads(record.msg)
					if type(data) is dict:
						policy = _event_policy()
						if "schema_version" in data:
							return serialize_event(parse_event(data, policy=policy), policy=policy)
						checked = sanitize_legacy_event(data.get("level"), data.get("event"),
							{key: value for key, value in data.items() if key not in {"level", "event"}}, policy=policy)
						if checked is not None:
							payload.update(checked)
							if "diagnostic" in data:
								envelope = parse_event(data["diagnostic"], policy=policy)
								if envelope.event_type != checked["event"] or envelope.level != checked["level"]:
									raise ValueError("diagnostic_projection")
								payload["diagnostic"] = json.loads(serialize_event(envelope, policy=policy))
							if "correlation_id" in payload and self.pseudonymize_legacy:
								payload["correlation_id"] = diagnostic_id(payload["correlation_id"])
			if record.exc_info and record.exc_info[0].__name__ in EXCEPTION_NAMES:
				payload["exception_type"] = record.exc_info[0].__name__
		except (ValueError, TypeError, RecursionError, OverflowError):
			pass  # No logging here: rejected payloads must neither leak nor recurse.
		encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
		if len(encoded.encode("utf-8")) > MAX_EVENT_BYTES:
			return json.dumps({"event": "RUNTIME_LOG", "logger": name, "level": level})
		return encoded


def safe_db_driver_code(error: BaseException) -> str | None:
	"""Return only structured, bounded SQLite/PostgreSQL driver codes."""
	if not isinstance(error, DBAPIError):
		return None
	original = error.orig
	if isinstance(original, sqlite3.Error):
		code = getattr(original, "sqlite_errorcode", None)
		name = getattr(original, "sqlite_errorname", None)
		if isinstance(code, int):
			if isinstance(name, str) and name.startswith("SQLITE_") and name.replace("_", "").isalnum():
				return name[:64]
			if code == sqlite3.SQLITE_BUSY:
				return "SQLITE_BUSY"
			if code == sqlite3.SQLITE_LOCKED:
				return "SQLITE_LOCKED"
			return f"SQLITE_{code & 0xff}"
		return None
	code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
	return code if isinstance(code, str) and len(code) == 5 and code.isalnum() and code.isascii() else None


def configure_observability_logging(
	path: Path | None = None,
	*,
	max_bytes: int | None = None,
	backup_count: int | None = None,
) -> Path:
	global _sql_writer, _jsonl_writer
	settings.validate_observability()
	log_path = Path(path or settings.observability_log_path)
	options = (log_path, max(1, max_bytes if max_bytes is not None else settings.observability_log_max_bytes),
		max(0, backup_count if backup_count is not None else settings.observability_log_backup_count), settings.is_production,
		settings.observability_log_rotation_seconds,settings.observability_jsonl_retention_days,settings.observability_log_quota_bytes,
		settings.observability_log_warning_fraction,settings.observability_log_critical_fraction,settings.observability_maintenance_interval_seconds,
		settings.observability_file_maintenance_operations,settings.observability_compression_timeout_seconds)
	for current_handler in list(structured_logger.handlers):
		if getattr(current_handler, _HANDLER_MARKER, False):
			if current_handler.writer.alive and getattr(current_handler, "options", None) == options:
				return log_path
			current_handler.close()
			if current_handler.writer.alive:
				raise RuntimeError("Previous JSONL writer is still closing")
			structured_logger.removeHandler(current_handler)
	if _sql_writer is None or not _sql_writer.alive:
		_sql_writer = BoundedWriter("sql", capacity=settings.observability_sql_queue_capacity,
			batch_size=settings.observability_sql_batch_size, flush_interval=settings.observability_sql_flush_interval_seconds,
			consume=lambda batch: _activity_batch(batch))
		_sql_writer.start()
	file = JsonlFile(log_path, options[1], options[2],rotation_seconds=settings.observability_log_rotation_seconds,
		retention_days=settings.observability_jsonl_retention_days,quota_bytes=settings.observability_log_quota_bytes,
		warning=settings.observability_log_warning_fraction,critical=settings.observability_log_critical_fraction,
		max_operations=settings.observability_file_maintenance_operations,compression_timeout=settings.observability_compression_timeout_seconds)
	_jsonl_writer = BoundedWriter("jsonl", capacity=settings.observability_jsonl_queue_capacity,
		batch_size=1, flush_interval=.01, consume=file.write, close=file.close,maintain=file.maintain,
		maintenance_interval=settings.observability_maintenance_interval_seconds,interrupt=file.stop.set)
	_jsonl_writer.start()
	handler = SnapshotQueueHandler(_jsonl_writer, SafeProductionFormatter(pseudonymize_legacy=settings.is_production), settings.observability_shutdown_timeout_seconds)
	handler.options = options
	setattr(handler, _HANDLER_MARKER, True)
	structured_logger.addHandler(handler)
	return log_path


def log_technical_event(level: str, event: str, **fields: object) -> None:
	try:
		if type(level) is not str:
			return
		policy = _event_policy()
		payload = sanitize_legacy_event(level.upper(), event, {**fields, "timestamp": utc_now().isoformat()}, policy=policy)
		if payload is None:
			return
		links = diagnostics.event_links()
		if links is not None:
			from app.core.event_catalog import EVENT_REGISTRY
			spec = EVENT_REGISTRY[event]
			# Existing kwargs/SQL correlation values retain their legacy meaning. Only
			# the server-owned context supplies operation/request/entity links for v1.
			if "usage_event_id" in payload:
				links["usage_event_id"] = payload["usage_event_id"]
			envelope = build_event(event, level=payload["level"], policy=policy, **links,
				status=payload.get("status"), error_code=payload.get("error_code"),
				metadata={key: value for key, value in payload.items() if key in spec.metadata})
			payload["diagnostic"] = json.loads(serialize_event(envelope, policy=policy))
		encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
		if len(encoded.encode("utf-8")) > MAX_EVENT_BYTES:
			return
		try:
			# Only the finite registry/level vocabulary reaches Prometheus labels.
			TECHNICAL_EVENTS.labels(payload["event"], payload["level"]).inc()
		except Exception:
			pass
		log_method = getattr(structured_logger, payload["level"].lower())
		log_method(encoded)
		if links is not None and structured_logger.isEnabledFor(logging.getLevelName(payload["level"])):
			diagnostics.event_submitted(envelope.event_id)
	except Exception:
		# Diagnostic IO must never replace the generation error or break finalization.
		pass


def _pricing_config(value: str | Mapping[str, object] | None = None) -> Mapping[str, object]:
	if isinstance(value, Mapping):
		return value
	raw = settings.ai_pricing_json if value is None else value
	try:
		parsed = json.loads(raw)
		return parsed if isinstance(parsed, Mapping) else {}
	except (TypeError, json.JSONDecodeError):
		return {}


def _rate(value: object) -> Decimal | None:
	try:
		rate = Decimal(str(value))
	except (InvalidOperation, TypeError, ValueError):
		return None
	return rate if rate >= 0 else None


def estimate_ai_cost_usd(
	*,
	provider: str,
	model: str,
	input_tokens: int | None,
	output_tokens: int | None,
	cached_tokens: int | None,
	pricing: str | Mapping[str, object] | None = None,
) -> Decimal | None:
	if input_tokens is None or output_tokens is None:
		return None
	provider_prices = _pricing_config(pricing).get(provider)
	if not isinstance(provider_prices, Mapping):
		return None
	model_prices = provider_prices.get(model)
	if not isinstance(model_prices, Mapping):
		return None
	input_rate = _rate(model_prices.get("input_per_million_usd"))
	output_rate = _rate(model_prices.get("output_per_million_usd"))
	if input_rate is None or output_rate is None:
		return None
	cached_rate = _rate(model_prices.get("cached_input_per_million_usd"))
	input_cost_tokens = max(input_tokens, 0)
	cost = Decimal(input_cost_tokens) * input_rate
	if cached_rate is not None and cached_tokens is not None:
		cached = min(max(cached_tokens, 0), input_cost_tokens)
		cost = Decimal(input_cost_tokens - cached) * input_rate + Decimal(cached) * cached_rate
	cost += Decimal(max(output_tokens, 0)) * output_rate
	return (cost / Decimal(1_000_000)).quantize(Decimal("0.00000001"))


def record_ai_usage_event(
	*,
	event_id: str,
	user_id: str | None,
	conversation_id: str | None,
	correlation_id: str | None,
	purpose: str,
	task_type: str,
	provider: str,
	model: str,
	prompt_version: str,
	reasoning_effort: str | None,
	status: str,
	input_tokens: int | None,
	output_tokens: int | None,
	cached_tokens: int | None,
	latency_ms: float,
	pricing: str | Mapping[str, object] | None = None,
) -> bool:
	total_tokens = input_tokens + output_tokens if input_tokens is not None and output_tokens is not None else None
	cost = estimate_ai_cost_usd(
		provider=provider,
		model=model,
		input_tokens=input_tokens,
		output_tokens=output_tokens,
		cached_tokens=cached_tokens,
		pricing=pricing,
	)
	with SessionLocal() as db:
		try:
			if db.get(AIUsageEvent, event_id) is not None:
				return False
			db.add(AIUsageEvent(
				id=event_id,
				**usage_links(user_id, conversation_id),
				user_id=user_id,
				conversation_id=conversation_id,
				correlation_id=correlation_id[:128] if correlation_id else None,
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
				total_tokens=total_tokens,
				latency_ms=latency_ms,
				estimated_cost_usd=cost,
			))
			db.commit()
			usage_recorded(event_id,provider,model,purpose,task_type,input_tokens,output_tokens,cached_tokens,total_tokens,cost)
			return True
		except IntegrityError:
			db.rollback()
			return False
		except Exception as error:
			db.rollback()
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
			return False


def _record_activity_immediate(
	*,
	user_id: str | None,
	event_type: str,
	resource_type: str,
	resource_id: str | None = None,
	status: str = "success",
	correlation_id: str | None = None,
) -> bool:
	with SessionLocal() as db:
		try:
			db.add(ActivityEvent(
				user_id=user_id,
				event_type=event_type,
				resource_type=resource_type,
				resource_id=resource_id,
				status=status,
				correlation_id=correlation_id[:128] if correlation_id else None,
			))
			db.commit()
			return True
		except Exception as error:
			db.rollback()
			log_technical_event(
				"error",
				"ACTIVITY_EVENT_PERSIST_FAILED",
				correlation_id=correlation_id,
				user_id=user_id,
				status="error",
				error_code=type(error).__name__,
			)
			return False


def _activity_batch(batch: list[str]) -> int:
	return persist_activity_batch(batch, SessionLocal)


def record_activity_event(**kwargs: object) -> bool:
	from app.core.event_catalog import EVENT_REGISTRY
	name = kwargs.get("event_type")
	spec = EVENT_REGISTRY.get(name) if type(name) is str else None
	if spec is not None and spec.guarantee == "critical_audit":
		# Preserve the existing synchronous critical path and canonical RoleChangeAudit transaction.
		return _record_activity_immediate(**kwargs)
	try:
		snapshot = activity_snapshot(**kwargs, policy=_event_policy())
		if _sql_writer is None:
			METRICS.call("dropped", "sql", "inc", 1, "closed")
			return False
		accepted = _sql_writer.submit(snapshot)
		if accepted and diagnostics.current_context() is not None:
			diagnostics.event_submitted(json.loads(snapshot)["row"]["id"])
		return accepted
	except Exception:
		METRICS.call("dropped", "sql", "inc", 1, "invalid")
		return False


def defer_ai_usage_event(**kwargs: object) -> None:
	with diagnostics.diagnostic_scope(diagnostics.capture_context()):
		diagnostics.bind_entities(usage_event_id=kwargs.get("event_id"))
		# Compatibility entrypoint, deliberately NOT a lossy telemetry mailbox.
		# Async application callsites await _log_ai_usage_async in an owned worker thread.
		record_ai_usage_event(**kwargs)


def defer_activity_event(**kwargs: object) -> None:
	record_activity_event(**kwargs)


async def drain_observability_writes() -> bool:
	from app.core.operational_usage import drain_usage
	await drain_usage()
	results = await asyncio.gather(*(writer.flush(settings.observability_shutdown_timeout_seconds)
		for writer in (_sql_writer, _jsonl_writer) if writer is not None))
	return all(results)


async def shutdown_observability_writers() -> bool:
	from app.core.operational_usage import drain_usage
	await drain_usage()
	writers = [writer for writer in (_sql_writer, _jsonl_writer) if writer is not None]
	for writer in writers:
		writer.stop()
	return all(await asyncio.gather(*(writer.shutdown(settings.observability_shutdown_timeout_seconds) for writer in writers)))


def summarize_ai_usage(
	db: Session,
	*,
	user_id: str | None = None,
	model: str | None = None,
	status: str | None = None,
	start: datetime | None = None,
	end: datetime | None = None,
) -> dict[str, object]:
	filters = []
	if user_id is not None:
		filters.append(AIUsageEvent.user_id == user_id)
	if model is not None:
		filters.append(AIUsageEvent.model == model)
	if status is not None:
		filters.append(AIUsageEvent.status == status)
	if start is not None:
		filters.append(AIUsageEvent.created_at >= start)
	if end is not None:
		filters.append(AIUsageEvent.created_at < end)
	row = db.execute(select(
		func.count(AIUsageEvent.id),
		func.sum(AIUsageEvent.input_tokens),
		func.sum(AIUsageEvent.output_tokens),
		func.sum(AIUsageEvent.estimated_cost_usd),
	).where(*filters)).one()
	return {
		"request_count": row[0],
		"input_tokens": row[1],
		"output_tokens": row[2],
		"estimated_cost_usd": row[3],
	}


def _known_sum(value: object, request_count: int) -> object:
	return value if value is not None else (0 if request_count == 0 else None)


def _usage_filters(user_id=None, start=None, provider=None, model=None, purpose=None, status=None):
	filters = []
	for column, value in ((AIUsageEvent.user_id, user_id), (AIUsageEvent.provider, provider),
		(AIUsageEvent.model, model), (AIUsageEvent.purpose, purpose), (AIUsageEvent.status, status)):
		if value is not None:
			filters.append(column == value)
	if start is not None:
		filters.append(AIUsageEvent.created_at >= start)
	return filters


def _usage_columns():
	return (
		func.count(AIUsageEvent.id),
		func.sum(case((AIUsageEvent.status == "success", 1), else_=0)),
		func.sum(case((AIUsageEvent.status == "error", 1), else_=0)),
		func.sum(case((AIUsageEvent.status == "cancelled", 1), else_=0)),
		func.sum(AIUsageEvent.input_tokens),
		func.sum(AIUsageEvent.output_tokens),
		func.sum(AIUsageEvent.cached_tokens),
		func.sum(AIUsageEvent.total_tokens),
		func.sum(AIUsageEvent.estimated_cost_usd),
		func.sum(case((AIUsageEvent.estimated_cost_usd.is_(None), 1), else_=0)),
		func.sum(case((AIUsageEvent.total_tokens.is_(None), 1), else_=0)),
	)


def _usage_totals(row):
	request_count = int(row[0] or 0)
	return {
		"request_count": request_count,
		"success_count": int(row[1] or 0),
		"error_count": int(row[2] or 0),
		"cancelled_count": int(row[3] or 0),
		"input_tokens": _known_sum(row[4], request_count),
		"output_tokens": _known_sum(row[5], request_count),
		"cached_tokens": _known_sum(row[6], request_count),
		"total_tokens": _known_sum(row[7], request_count),
		"estimated_cost_usd": row[8],
		"unknown_cost_count": int(row[9] or 0),
		"unknown_token_count": int(row[10] or 0),
	}


def aggregate_ai_usage(
	db: Session,
	*,
	user_id: str | None,
	start: datetime | None = None,
	provider: str | None = None,
	model: str | None = None,
	purpose: str | None = None,
	status: str | None = None,
) -> dict[str, object]:
	filters = _usage_filters(user_id=user_id, provider=provider, model=model, purpose=purpose, status=status)
	if start is not None:
		filters.append(AIUsageEvent.created_at >= start)
	row = db.execute(select(*_usage_columns()).where(*filters)).one()
	totals = _usage_totals(row)

	def grouped(*columns) -> list[dict[str, object]]:
		rows = db.execute(select(
			*columns,
			func.count(AIUsageEvent.id),
			func.sum(AIUsageEvent.total_tokens),
			func.sum(AIUsageEvent.estimated_cost_usd),
			func.sum(case((AIUsageEvent.estimated_cost_usd.is_(None), 1), else_=0)),
		).where(*filters).group_by(*columns).order_by(
			func.count(AIUsageEvent.id).desc(),
			*columns,
		)).all()
		return [{
			"keys": tuple(row[:len(columns)]),
			"request_count": int(row[len(columns)] or 0),
			"total_tokens": row[len(columns) + 1],
			"estimated_cost_usd": row[len(columns) + 2],
			"unknown_cost_count": int(row[len(columns) + 3] or 0),
		} for row in rows]

	return {
		"totals": totals,
		"models": grouped(AIUsageEvent.provider, AIUsageEvent.model),
		"purposes": grouped(AIUsageEvent.purpose),
	}


def paginate_ai_usage_events(
	db: Session,
	*,
	user_id: str | None,
	page: int,
	page_size: int,
	start: datetime | None = None,
	provider: str | None = None,
	model: str | None = None,
	purpose: str | None = None,
	status: str | None = None,
) -> tuple[list[AIUsageEvent], int]:
	filters = _usage_filters(user_id=user_id, provider=provider, model=model, purpose=purpose, status=status)
	if start is not None:
		filters.append(AIUsageEvent.created_at >= start)
	total = int(db.scalar(select(func.count(AIUsageEvent.id)).where(*filters)) or 0)
	events = list(db.scalars(
		select(AIUsageEvent)
		.where(*filters)
		.order_by(AIUsageEvent.created_at.desc(), AIUsageEvent.id.desc())
		.offset((page - 1) * page_size)
		.limit(page_size)
	))
	return events, total


def paginate_activity_events(
	db: Session,
	*,
	user_id: str | None,
	page: int,
	page_size: int,
	start: datetime | None = None,
	event_type: str | None = None,
) -> tuple[list[ActivityEvent], int]:
	filters = [] if user_id is None else [ActivityEvent.user_id == user_id]
	if start is not None:
		filters.append(ActivityEvent.created_at >= start)
	if event_type:
		filters.append(ActivityEvent.event_type == event_type)
	total = int(db.scalar(select(func.count(ActivityEvent.id)).where(*filters)) or 0)
	events = list(db.scalars(
		select(ActivityEvent)
		.where(*filters)
		.order_by(ActivityEvent.created_at.desc(), ActivityEvent.id.desc())
		.offset((page - 1) * page_size)
		.limit(page_size)
	))
	return events, total


def list_auth_activity(db: Session, user_id: str, *, limit: int = 20) -> list[ActivityEvent]:
	return list(db.scalars(
		select(ActivityEvent)
		.where(
			ActivityEvent.user_id == user_id,
			ActivityEvent.event_type.in_(("auth.login", "auth.logout")),
		)
		.order_by(ActivityEvent.created_at.desc(), ActivityEvent.id.desc())
		.limit(min(max(limit, 1), 100))
	))


def latest_successful_login(db: Session, user_id: str) -> datetime | None:
	return db.scalar(
		select(ActivityEvent.created_at)
		.where(
			ActivityEvent.user_id == user_id,
			ActivityEvent.event_type == "auth.login",
			ActivityEvent.status == "success",
		)
		.order_by(ActivityEvent.created_at.desc(), ActivityEvent.id.desc())
		.limit(1)
	)


def list_activity_history(db: Session, user_id: str, *, limit: int = 100) -> list[ActivityEvent]:
	return list(db.scalars(
		select(ActivityEvent)
		.where(ActivityEvent.user_id == user_id)
		.order_by(ActivityEvent.created_at.desc(), ActivityEvent.id.desc())
		.limit(min(max(limit, 1), 500))
	))


def technical_events_by_correlation_id(
	correlation_id: str,
	*,
	path: Path | None = None,
	backup_count: int | None = None,
) -> list[dict[str, Any]]:
	log_path = Path(path or settings.observability_log_path)
	archives = max(0, backup_count if backup_count is not None else settings.observability_log_backup_count)
	result: list[dict[str, Any]] = []
	from app.generation.timeline_jsonl import _read_chunks, MAX_LINES
	from itertools import chain, islice
	chunks,_ = _read_chunks(log_path,archives)
	for line in islice(chain.from_iterable(chunk.splitlines() for chunk in chunks),MAX_LINES):
		try:
			payload = json.loads(line)
		except (ValueError,UnicodeError,RecursionError):
			continue
		if isinstance(payload, dict) and payload.get("correlation_id") == correlation_id:
			result.append(payload)
	return result


def paginate_ai_usage_users(db: Session, *, page: int, page_size: int, **filters):
	groups = select(AIUsageEvent.user_id.label("user_id"), *_usage_columns()).where(
		*_usage_filters(**filters)
	).group_by(AIUsageEvent.user_id).subquery()
	total = int(db.scalar(select(func.count()).select_from(groups)) or 0)
	rows = db.execute(select(groups).order_by(
		groups.c[1].desc(), groups.c.user_id.asc().nulls_last()
	).offset((page - 1) * page_size).limit(page_size)).all()
	return [(row[0], _usage_totals(row[1:])) for row in rows], total
