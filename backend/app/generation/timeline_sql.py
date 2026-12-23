"""Bounded indexed SQL branches; no guesses from legacy correlation/time/model/content."""
import json
from datetime import datetime, timezone
from uuid import UUID
from sqlalchemy import func, select
from app.core.event_catalog import APP_ERROR_CODES, EVENT_REGISTRY
from app.core.event_contracts import parse_event, validate_field
from app.core.models import AIUsageEvent, ActivityEvent, GenerationRun
from app.generation.timeline_models import RunSnapshot, SourceInfo

MAX_SQL_ROWS = 256  # Per indexed direct/root branch, not an unbounded COUNT/scan.


def uuid_or_none(value):
    try:
        return value if type(value) is str and str(UUID(value)) == value and UUID(value).int else None
    except (ValueError, TypeError):
        return None


def utc(value):
    if type(value) is not datetime:
        raise ValueError("timestamp")
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def safe_value(kind, value, policy):
    try:
        return validate_field(EVENT_REGISTRY["AI_USAGE"].metadata[kind], value, policy)
    except (ValueError, TypeError):
        return None


def load_run(db, run_id, policy):
    row = db.execute(select(GenerationRun.id, GenerationRun.user_id, GenerationRun.conversation_id,
        GenerationRun.diagnostic_correlation_id, GenerationRun.origin_request_id, GenerationRun.origin_instance_id,
        GenerationRun.status, GenerationRun.created_at, GenerationRun.started_at, GenerationRun.finished_at,
        func.substr(GenerationRun.provider, 1, 33).label("provider"), func.substr(GenerationRun.model, 1, 161).label("model"),
        func.substr(GenerationRun.error_code, 1, 81).label("error_code")).where(GenerationRun.id == run_id)).first()
    if row is None:
        return None
    if not all(uuid_or_none(value) for value in (row.id, row.user_id, row.conversation_id)):
        raise ValueError("run_identity")
    return RunSnapshot(id=row.id, user_id=row.user_id, conversation_id=row.conversation_id,
        diagnostic_correlation_id=uuid_or_none(row.diagnostic_correlation_id),
        origin_request_id=uuid_or_none(row.origin_request_id), origin_instance_id=uuid_or_none(row.origin_instance_id),
        status=row.status.value, created_at=utc(row.created_at), started_at=utc(row.started_at) if row.started_at else None,
        finished_at=utc(row.finished_at) if row.finished_at else None, provider=safe_value("provider", row.provider, policy),
        model=safe_value("model", row.model, policy), error_code=row.error_code if row.error_code in APP_ERROR_CODES else None)


def unique_root(db, run):
    if run.diagnostic_correlation_id is None:
        return False
    ids = list(db.scalars(select(GenerationRun.id).where(
        GenerationRun.diagnostic_correlation_id == run.diagnostic_correlation_id).limit(2)))
    return ids == [run.id]


def _branches(db, model, columns, run, root_unique, snapshot_at, info):
    scopes = [model.generation_run_id == run.id]
    if root_unique:
        scopes.append(model.diagnostic_correlation_id == run.diagnostic_correlation_id)
    rows = {}
    for scope in scopes:
        branch = db.execute(select(*columns).where(scope, model.user_id == run.user_id,
            model.created_at <= snapshot_at).order_by(model.created_at, model.id).limit(MAX_SQL_ROWS + 1)).all()
        info.truncated |= len(branch) > MAX_SQL_ROWS
        info.records_read += min(len(branch), MAX_SQL_ROWS)
        for row in branch[:MAX_SQL_ROWS]:
            rows[row.id] = row
    return rows.values()


def activity_events(db, run, root_unique, snapshot_at, policy):
    m, info, events = ActivityEvent, SourceInfo(), []
    columns = [m.id, m.user_id, m.event_type, m.status, m.created_at, m.diagnostic_correlation_id,
               m.request_id, m.generation_run_id, m.diagnostic_schema_version,
               func.substr(m.diagnostic_envelope, 1, 8193).label("diagnostic_envelope")]
    for row in _branches(db, m, columns, run, root_unique, snapshot_at, info):
        if row.diagnostic_envelope is None:
            info.legacy_records += 1
            continue
        try:
            if type(row.diagnostic_envelope) is not str or len(row.diagnostic_envelope.encode("utf-8")) > 8192:
                raise ValueError("size")
            event = parse_event(json.loads(row.diagnostic_envelope), policy=policy)
            if (event.event_id, event.user_id, event.event_type, event.status, event.created_at,
                event.correlation_id, event.request_id, event.generation_run_id, event.schema_version) != (
                row.id, row.user_id, row.event_type, row.status, utc(row.created_at), row.diagnostic_correlation_id,
                row.request_id, row.generation_run_id, row.diagnostic_schema_version):
                raise ValueError("projection")
            events.append(event)
        except (ValueError, TypeError, RecursionError):
            info.invalid_records += 1
    return events, info


def usage_events(db, run, root_unique, snapshot_at, policy):
    m, info, events = AIUsageEvent, SourceInfo(), []
    names = ("id", "user_id", "conversation_id", "diagnostic_correlation_id", "request_id", "generation_run_id",
             "created_at", "input_tokens", "output_tokens", "cached_tokens", "total_tokens", "latency_ms")
    columns = [getattr(m, name) for name in names] + [func.substr(getattr(m, name), 1, limit + 1).label(name)
        for name, limit in (("status", 16), ("provider", 32), ("model", 160), ("purpose", 64), ("task_type", 32), ("prompt_version", 64))]
    for row in _branches(db, m, columns, run, root_unique, snapshot_at, info):
        try:
            values = {name: safe_value(name, getattr(row, name, None), policy) for name in EVENT_REGISTRY["AI_USAGE"].metadata}
            event = parse_event(dict(event_id=row.id, event_type="AI_USAGE", schema_version=1, category="agent",
                level="INFO" if row.status == "success" else "WARNING", status=row.status, actor_type="agent",
                user_id=row.user_id, conversation_id=row.conversation_id, generation_run_id=row.generation_run_id,
                correlation_id=row.diagnostic_correlation_id, request_id=row.request_id, usage_event_id=row.id,
                created_at=utc(row.created_at), metadata={key: value for key, value in values.items() if value is not None}), policy=policy)
            events.append(event)
        except (ValueError, TypeError, AttributeError):
            info.invalid_records += 1
    return events, info
