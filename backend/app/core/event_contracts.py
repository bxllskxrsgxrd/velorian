"""Versioned, bounded events and the explicit v0 JSONL compatibility boundary.

No IO, application imports, database models, exception rendering or delivery guarantees here.
Only build_event may mint an identity; parsing historical records never invents missing links.
"""
import hashlib
import json
import math
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from app.core import event_catalog as catalog

MAX_METADATA_BYTES = 4096
MAX_EVENT_BYTES = 8192
MAX_METADATA_FIELDS = 64
INSTANCE_ID = str(uuid4())
_IDENTIFIER_FIELDS = frozenset({"user_id", "actor_user_id", "subject_user_id", "correlation_id", "request_id",
    "generation_run_id", "conversation_id", "project_id", "usage_event_id", "parent_event_id", "instance_id"})
_DB_CODES = frozenset(name for name in vars(sqlite3) if name.startswith("SQLITE_")) | frozenset(f"SQLITE_{n}" for n in range(256)) | frozenset({
    "08000", "08001", "08003", "08006", "22001", "22003", "22007", "22P02", "23000", "23502", "23503", "23505",
    "23514", "25P02", "40001", "40P01", "42P01", "42703", "53300", "53400", "55P03", "57014", "57P01", "57P02", "57P03", "XX000"})
_ACTORS = frozenset({"user", "agent", "system", "operator", "anonymous"})


class EventValidationError(ValueError):
    """Contains a fixed diagnostic code only, never the rejected data or its repr."""


@dataclass(frozen=True)
class EventPolicy:
    """Trusted server vocabulary, never populated from HTTP or provider responses."""
    models: frozenset[str] = frozenset()
    endpoints: frozenset[str] = frozenset({"unmatched"})
    prompt_versions: frozenset[str] = frozenset({"chat:v1", "title:v4", "branch_summary:v5", "knowledge:v1", "file_generation:v1", "memory_extraction:v1"})
    app_versions: frozenset[str] = frozenset()
    legacy_identifiers: frozenset[str] = frozenset()


class EventEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    event_id: str
    event_type: str
    schema_version: Literal[1]
    category: catalog.Category
    level: str
    status: str | None = None
    actor_type: catalog.Actor
    user_id: str | None = None
    actor_user_id: str | None = None
    subject_user_id: str | None = None
    correlation_id: str | None = None
    request_id: str | None = None
    generation_run_id: str | None = None
    conversation_id: str | None = None
    project_id: str | None = None
    usage_event_id: str | None = None
    parent_event_id: str | None = None
    created_at: datetime
    recorded_at: datetime | None = None
    duration_ms: float | int | None = None
    sequence: int | None = None
    error_code: str | None = None
    app_version: str | None = None
    instance_id: str | None = None
    metadata: dict[str, object]


def _fail(code: str) -> None:
    raise EventValidationError(code)


def _text(value: object, maximum: int = 1024) -> str:
    if type(value) is not str or not value or len(value) > maximum:
        _fail("string")
    if any(unicodedata.category(char).startswith("C") or char in "\u2028\u2029" for char in value):
        _fail("string")
    return value


def _uuid(value: object) -> str:
    text = _text(value, 36)
    try:
        normalized = str(UUID(text))
    except ValueError:
        _fail("identifier")
    if text != normalized or UUID(text).int == 0:
        _fail("identifier")
    return normalized


def _time(value: object) -> datetime:
    if type(value) is str:
        try:
            value = datetime.fromisoformat(_text(value, 40))
        except ValueError:
            _fail("timestamp")
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        _fail("timestamp")
    return value.astimezone(timezone.utc)


def _number(value: object, *, maximum: int, integer: bool = False) -> int | float:
    if type(value) not in ((int,) if integer else (int, float)):
        _fail("number")
    if value < 0 or value > maximum or not math.isfinite(value):
        _fail("number")
    return value


def _member(value: object, allowed: frozenset[str], maximum: int = 1024) -> str:
    text = _text(value, maximum)
    if text not in allowed:
        _fail("value")
    return text


def validate_field(rule: catalog.FieldRule, value: object, policy: EventPolicy) -> object:
    if value is None and not rule.required:
        return None
    if rule.kind == "enum":
        return _member(value, rule.values)
    if rule.kind in {"integer", "number"}:
        return _number(value, maximum=rule.maximum, integer=rule.kind == "integer")
    if rule.kind == "http_status":
        return _number(value, maximum=599, integer=True) if type(value) is int and value >= 100 else _fail("value")
    if rule.kind == "db_code":
        return _member(value, _DB_CODES, 64)
    if rule.kind in {"model", "prompt_version", "endpoint", "app_version"}:
        vocab = getattr(policy, {"model": "models", "prompt_version": "prompt_versions", "endpoint": "endpoints", "app_version": "app_versions"}[rule.kind])
        text = _member(value, vocab, 256 if rule.kind == "endpoint" else 160)
        # Membership proves provenance; syntax also prevents accidental secrets in deployment configuration.
        if not re.fullmatch(r"[A-Za-z0-9_./:{}-]+", text) or text.lower().startswith(("sk_", "sk-", "gsk_", "bearer")):
            _fail("technical_value")
        return text
    _fail("field_rule")


def _json(data: dict[str, object], maximum: int, code: str) -> str:
    # Call only after structural/type validation. No default=str, ORM conversion or repr fallback.
    encoded = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)
    if len(encoded.encode("utf-8")) > maximum:
        _fail(code)
    return encoded


def _metadata(value: object, spec: catalog.EventSpec, policy: EventPolicy) -> dict[str, object]:
    if type(value) is not dict or len(value) > MAX_METADATA_FIELDS:
        _fail("metadata_structure")
    if any(type(key) is not str or key not in spec.metadata for key in value):
        _fail("metadata_field")
    result = {key: validate_field(spec.metadata[key], item, policy) for key, item in value.items()}
    if any(rule.required and result.get(key) is None for key, rule in spec.metadata.items()):
        _fail("required_field")
    _json(result, MAX_METADATA_BYTES, "metadata_size")
    return result


def parse_event(payload: object, *, policy: EventPolicy = EventPolicy()) -> EventEnvelope:
    """Strict v1 parsing: absent optional links stay null; no invented historical identity/time."""
    if type(payload) is not dict or len(payload) > len(EventEnvelope.model_fields):
        _fail("envelope")
    if any(type(key) is not str or key not in EventEnvelope.model_fields for key in payload):
        _fail("envelope_field")
    name = _text(payload.get("event_type"), 80)
    spec = catalog.EVENT_REGISTRY.get(name)
    if spec is None:
        _fail("event_type")
    data = dict(payload)
    data["metadata"] = _metadata(data.get("metadata"), spec, policy)
    _member(data.get("level"), spec.levels, 8)
    _member(data.get("actor_type"), _ACTORS, 12)
    if type(data.get("category")) is not str or data["category"] != spec.category or type(data.get("schema_version")) is not int or data["schema_version"] != spec.schema_version:
        _fail("schema")
    for key in _IDENTIFIER_FIELDS | {"event_id"}:
        if data.get(key) is not None:
            data[key] = _uuid(data[key])
    for key in ("created_at", "recorded_at"):
        if data.get(key) is not None:
            data[key] = _time(data[key])
    for key, allowed in (("status", spec.statuses), ("error_code", spec.error_codes)):
        if data.get(key) is not None:
            _member(data[key], allowed, 80)
    if data.get("duration_ms") is not None:
        _number(data["duration_ms"], maximum=catalog.DURATION.maximum)
    if data.get("sequence") is not None:
        _number(data["sequence"], maximum=catalog.COUNT.maximum, integer=True)
    if data.get("app_version") is not None:
        validate_field(catalog.FieldRule("app_version"), data["app_version"], policy)
    try:
        envelope = EventEnvelope.model_validate(data)
    except ValidationError:
        raise EventValidationError("envelope") from None
    _json(_payload(envelope), MAX_EVENT_BYTES, "event_size")
    return envelope


def _payload(event: EventEnvelope) -> dict[str, object]:
    # Avoid Pydantic's recursive serialization before metadata has been checked.
    data = {key: getattr(event, key) for key in EventEnvelope.model_fields}
    for key in ("created_at", "recorded_at"):
        if data[key] is not None:
            data[key] = data[key].isoformat()
    return data


def build_event(event_type: str, *, level: str, policy: EventPolicy = EventPolicy(), **fields: object) -> EventEnvelope:
    """Mint a server event, validating every field. This function does not persist anything."""
    spec = catalog.EVENT_REGISTRY.get(event_type) if type(event_type) is str else None
    if spec is None:
        _fail("event_type")
    if {"event_id", "schema_version", "category"} & fields.keys():
        _fail("server_field")
    return parse_event({"event_id": str(uuid4()), "event_type": event_type, "schema_version": spec.schema_version,
        "category": spec.category, "level": level, "actor_type": spec.actor_type,
        "created_at": datetime.now(timezone.utc), "recorded_at": None, "instance_id": INSTANCE_ID,
        "metadata": {}, **fields}, policy=policy)


def serialize_event(event: EventEnvelope, *, policy: EventPolicy = EventPolicy()) -> str:
    # Revalidate even a mutated metadata dict or a model_construct/model_copy bypass.
    if type(event) is not EventEnvelope:
        _fail("envelope")
    checked = parse_event({key: getattr(event, key) for key in EventEnvelope.model_fields}, policy=policy)
    return _json(_payload(checked), MAX_EVENT_BYTES, "event_size")


def _legacy_identifier(value: object, policy: EventPolicy, *, correlation: bool = False) -> str:
    text = _text(value, 4096)
    if correlation:
        try:
            return _uuid(text)
        except EventValidationError:
            if text in policy.legacy_identifiers:
                return text
            # Existing v0 diagnostic pseudonym, not a new operation/entity identifier.
            return str(UUID(hex=hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]))
    if text in policy.legacy_identifiers:
        return text
    return _uuid(text)


def sanitize_legacy_event(level: object, name: object, fields: object, *, policy: EventPolicy = EventPolicy()) -> dict[str, object] | None:
    """v0 projection: retain valid fields individually; never reinterpret it as a complete v1 trace."""
    if type(name) is not str or type(level) is not str or type(fields) is not dict or len(fields) > MAX_METADATA_FIELDS:
        return None
    spec = catalog.EVENT_REGISTRY.get(name)
    if spec is None or level not in spec.levels:
        return None
    result: dict[str, object] = {"event": name, "level": level}
    for key, value in fields.items():
        if type(key) is not str or value is None:
            continue  # Historical absence remains absence, never guessed.
        try:
            if key in {"timestamp"}:
                result[key] = _time(value).isoformat()
            elif key in {"correlation_id", "user_id", "run_id", "usage_event_id"}:
                result[key] = _legacy_identifier(value, policy, correlation=key == "correlation_id")
            elif key == "status":
                result[key] = _member(value, spec.statuses, 80)
            elif key == "error_code":
                result[key] = _member(value, spec.error_codes, 80)
            elif key == "sequence":
                result[key] = _number(value, maximum=catalog.COUNT.maximum, integer=True)
            elif key in spec.metadata:
                result[key] = validate_field(spec.metadata[key], value, policy)
        except EventValidationError:
            continue
    if any(rule.required and key not in result for key, rule in spec.metadata.items()):
        return None
    _json({key: value for key, value in result.items() if key in spec.metadata}, MAX_METADATA_BYTES, "metadata_size")
    _json(result, MAX_EVENT_BYTES, "event_size")
    return result
