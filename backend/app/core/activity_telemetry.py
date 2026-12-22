"""Validated immutable ActivityEvent snapshots; critical/operational records never enter here."""
import json
import sqlite3
import time
from datetime import datetime
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core import diagnostic_context as diagnostics
from app.core.event_catalog import EVENT_REGISTRY
from app.core.event_contracts import EventPolicy, EventValidationError, build_event, parse_event, serialize_event
from app.core.telemetry_metrics import METRICS
from app.core.telemetry_writer import WriteFailure

_RESOURCES = frozenset({"user", "conversation", "knowledge_item", "message", "attachment", "project", "approach"})
_ROW_KEYS = frozenset({"id", "user_id", "event_type", "resource_type", "resource_id", "status", "correlation_id", "created_at"})
_INHERIT = object()


def _id(value):
    if value is None:
        return None
    if type(value) is not str or len(value) != 36:
        raise EventValidationError("identifier")
    try:
        if str(UUID(value)) == value and UUID(value).int:
            return value
    except ValueError:
        pass
    raise EventValidationError("identifier")


def activity_snapshot(*, user_id, event_type, resource_type, resource_id=None, status="success",
                      correlation_id=None, conversation_id=_INHERIT, project_id=_INHERIT,
                      generation_run_id=_INHERIT, policy=EventPolicy()) -> str:
    spec = EVENT_REGISTRY.get(event_type) if type(event_type) is str else None
    if spec is None or spec.guarantee != "best_effort" or spec.destination != "activity_store" or resource_type not in _RESOURCES:
        raise EventValidationError("activity_type")
    user_id, resource_id = _id(user_id), _id(resource_id)
    # Unknown, client-controlled legacy strings are absent, never relabelled as a server root.
    try:
        legacy_correlation = correlation_id if correlation_id in policy.legacy_identifiers else _id(correlation_id)
    except (EventValidationError, TypeError):
        legacy_correlation = None
    links = diagnostics.event_links() or {}
    if links.get('user_id') not in (None, user_id):
        raise EventValidationError('activity_owner')
    for name, value in (('conversation_id',conversation_id),('project_id',project_id),('generation_run_id',generation_run_id)):
        if value is not _INHERIT: links[name] = _id(value)
    links["user_id"] = user_id
    envelope = build_event(event_type, level="INFO", status=status, actor_user_id=user_id,
                           subject_user_id=user_id, policy=policy, **links)
    row = {"id": envelope.event_id, "user_id": user_id, "event_type": event_type, "resource_type": resource_type,
           "resource_id": resource_id, "status": status, "correlation_id": legacy_correlation,
           "created_at": envelope.created_at.isoformat()}
    encoded = json.dumps({"row": row, "diagnostic": json.loads(serialize_event(envelope, policy=policy))},
                         ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 8192:
        raise EventValidationError("event_size")
    return encoded


def _row(snapshot):
    data = json.loads(snapshot)
    row = data["row"]
    if type(row) is not dict or set(row) != _ROW_KEYS:
        raise EventValidationError("activity_row")
    event = parse_event(data["diagnostic"])
    spec = EVENT_REGISTRY.get(row["event_type"])
    if spec is None or spec.guarantee != "best_effort" or spec.destination != "activity_store":
        raise EventValidationError("activity_type")
    if row["resource_type"] not in _RESOURCES or row["id"] != event.event_id or row["event_type"] != event.event_type or row["status"] != event.status:
        raise EventValidationError("activity_row")
    _id(row["id"]), _id(row["user_id"]), _id(row["resource_id"])
    if row["user_id"] != event.user_id or row["created_at"] != event.created_at.isoformat():
        raise EventValidationError("activity_row")
    # Nullable actor/subject in pre-LOG.2.3 snapshots remains compatible, never invented on replay.
    if event.actor_type != 'user' or any(uid not in (None,row['user_id']) for uid in (event.actor_user_id,event.subject_user_id)):
        raise EventValidationError('activity_owner')
    # correlation_id was validated before queueing (including explicitly trusted test fixtures).
    if row["correlation_id"] is not None and (type(row["correlation_id"]) is not str or len(row["correlation_id"]) > 128):
        raise EventValidationError("activity_row")
    if event.recorded_at is not None:
        raise EventValidationError("recorded_at")
    encoded = serialize_event(event)
    return {**row, "created_at": datetime.fromisoformat(row["created_at"]),
            "diagnostic_correlation_id": event.correlation_id, "request_id": event.request_id,
            "generation_run_id": event.generation_run_id, "diagnostic_schema_version": event.schema_version,
            "diagnostic_envelope": encoded, "recorded_at": None}


def _transient(error):
    if not isinstance(error, DBAPIError):
        return False
    original = error.orig
    return (getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)) in {"40001", "40P01", "55P03"} or (
        isinstance(original, sqlite3.Error) and getattr(original, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})


def _insert(rows, session_factory):
    from app.core.models import ActivityEvent, User
    from sqlalchemy import select
    for attempt in range(3):
        # All acquisition, execution, rollback and close happen in this writer thread.
        with session_factory() as db:
            committing = False
            accepted = rows
            try:
                # Offline purge stops writers; PG KEY SHARE prevents deletion without blocking role updates.
                # Do not let SET NULL, disabled SQLite FK or replay resurrect a deleted identity.
                users = {}
                for uid in sorted({r['user_id'] for r in rows if r['user_id']}):
                    user = db.scalar(select(User).where(User.id == uid).with_for_update(read=True,key_share=True))
                    if user is not None and user.password_hash != '!': users[uid] = True
                accepted = [r for r in rows if r['user_id'] is None or r['user_id'] in users]
                if not accepted:
                    METRICS.call('dropped','sql','inc',len(rows),'invalid')
                    return 0
                insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
                result = db.execute(insert(ActivityEvent).values(accepted).on_conflict_do_nothing(index_elements=["id"]).returning(ActivityEvent.id))
                written = len(result.scalars().all())
                # Compare inside the same transaction, after unique-PK arbitration.
                # Envelope bytes are canonical; legacy resource columns are outside v1.
                existing = {r.id: r for r in db.scalars(select(ActivityEvent).where(
                    ActivityEvent.id.in_([r['id'] for r in accepted])))}
                conflicts = sum(any(getattr(existing[row['id']], name) != row[name] for name in (
                    'user_id', 'event_type', 'resource_type', 'resource_id', 'status', 'correlation_id',
                    'diagnostic_correlation_id', 'request_id', 'generation_run_id',
                    'diagnostic_schema_version', 'diagnostic_envelope')) for row in accepted)
                committing = True
                db.commit()
                METRICS.call('dropped','sql','inc',len(rows)-len(accepted),'invalid')
                if conflicts:
                    from app.core.observability import log_technical_event
                    METRICS.call("dropped", "sql", "inc", conflicts, "invalid")
                    log_technical_event("error", "ACTIVITY_EVENT_PERSIST_FAILED", status="error", error_code="ValueError")
                return written
            except Exception as error:
                try:
                    db.rollback()
                except Exception:
                    pass
                if _transient(error) and attempt < 2:
                    time.sleep(.025 * (attempt + 1))
                    continue
                if isinstance(error, IntegrityError):
                    raise
                # Even with stable PKs we do not blindly retry a lost commit acknowledgement.
                METRICS.call('dropped','sql','inc',len(rows)-len(accepted),'invalid')
                raise WriteFailure("unknown_commit" if committing and not _transient(error) else "write_error",
                                   failed=len(accepted)) from None


def persist_activity_batch(snapshots, session_factory):
    rows = []
    for item in snapshots:
        try:
            rows.append(_row(item))
        except (ValueError, TypeError, KeyError, RecursionError):
            METRICS.call("dropped", "sql", "inc", 1, "invalid")
    if not rows:
        return 0
    try:
        return _insert(rows, session_factory)
    except IntegrityError:
        # The failed statement/transaction was rolled back. Isolate poison rows with a finite
        # fallback (at most batch_size transactions), preserving valid neighbours and fixed IDs.
        METRICS.call("errors", "sql", "inc", 1, "invalid")
        written = 0
        for index, row in enumerate(rows):
            try:
                written += _insert([row], session_factory)
            except IntegrityError:
                METRICS.call("dropped", "sql", "inc", 1, "invalid")
            except WriteFailure as error:
                raise WriteFailure(error.reason, written=written, failed=len(rows) - index) from None
        return written
    except WriteFailure as error:
        raise WriteFailure(error.reason, failed=error.failed if error.failed is not None else len(rows)) from None
