"""Durable audit writes; no lossy queue, credentials, raw errors or arbitrary updates."""
import asyncio
import json
from threading import BoundedSemaphore
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from prometheus_client import Counter
from app.core.database import SessionLocal
from app.core.models import SecurityAuditEvent, User
from app.core.errors import AppError
from app.core import diagnostic_context as diagnostics
from app.core.event_contracts import build_event, parse_event, serialize_event
from app.core.event_catalog import EXPORT_PREPARED, SECURITY_TYPES

DENIAL_SLOTS = BoundedSemaphore(2)
FAILURES = Counter('velorian_security_audit_failures_total', 'Audit failures, not proof of absent commit', ['reason'])


class SecurityAuditError(AppError):
    def __init__(self, _reason=None):
        super().__init__(503, 'SECURITY_AUDIT_UNAVAILABLE', 'Не удалось выполнить операцию. Попробуйте позже.')


def failed(reason):
    if reason not in {'conflict','storage','saturated','invalid','mandatory'}: reason = 'invalid'
    try: FAILURES.labels(reason).inc()
    except Exception: pass
    try:
        from app.core.observability import log_technical_event
        with diagnostics.diagnostic_scope(None):
            log_technical_event('error', 'RUNTIME_LOG', logger='velorian.observability', exception_type='RuntimeError')
    except Exception: pass


def make_event(kind, *, status, actor_type='anonymous', actor_user_id=None, subject_user_id=None, source='http', error_code=None):
    context = diagnostics.capture_context()
    links = {k: getattr(context,k) for k in ('correlation_id','request_id','instance_id')} if context else {}
    return build_event(kind, level='WARNING' if status == 'denied' else 'INFO', status=status,
        actor_type=actor_type, actor_user_id=actor_user_id, subject_user_id=subject_user_id,
        error_code=error_code, metadata={'source': source}, **links)


def _values(event):
    encoded = serialize_event(event)
    forbidden = ('user_id','conversation_id','project_id','usage_event_id','parent_event_id','sequence')
    if event.event_type != EXPORT_PREPARED: forbidden += ('generation_run_id',)
    elif (event.generation_run_id is None or event.actor_type != 'user' or event.actor_user_id is None
          or event.subject_user_id is not None or not 0 < event.metadata['export_bytes'] <= 512 * 1024):
        raise SecurityAuditError()
    if event.event_type not in SECURITY_TYPES or event.recorded_at is not None or any(getattr(event,k) is not None for k in forbidden):
        raise SecurityAuditError()
    return dict(id=event.event_id, event_type=event.event_type, schema_version=event.schema_version,
        actor_type=event.actor_type, actor_user_id=event.actor_user_id, subject_user_id=event.subject_user_id,
        diagnostic_correlation_id=event.correlation_id, request_id=event.request_id, instance_id=event.instance_id,
        status=event.status, error_code=event.error_code, created_at=event.created_at, recorded_at=None, envelope=encoded)


def append_event(db, event):
    """Append or identify an immutable replay. Caller owns commit and business rollback."""
    try:
        values = _values(event)
        existing = db.get(SecurityAuditEvent, event.event_id)
        if existing is not None:
            if existing.envelope != values['envelope']: failed('conflict')
            return False
        # Lock identities in fixed order; offline purge locks its user before scanning events.
        for uid in sorted({v for v in (event.actor_user_id,event.subject_user_id) if v}):
            user = db.scalar(select(User).where(User.id == uid).with_for_update())
            if user is None or user.password_hash == '!': raise SecurityAuditError()
        insert = sqlite_insert if db.get_bind().dialect.name == 'sqlite' else pg_insert
        inserted = db.execute(insert(SecurityAuditEvent).values(values).on_conflict_do_nothing(index_elements=['id']).returning(SecurityAuditEvent.id)).scalar_one_or_none()
        if inserted is None:
            existing = db.get(SecurityAuditEvent,event.event_id)
            if existing.envelope != values['envelope']: failed('conflict')
        return inserted is not None
    except SecurityAuditError: raise
    except Exception: raise SecurityAuditError() from None


def require_event(db, event):
    try:
        append_event(db,event)
        row = db.get(SecurityAuditEvent,event.event_id)
        if row is None or row.envelope != serialize_event(event): raise SecurityAuditError()
    except Exception:
        failed('mandatory')
        raise SecurityAuditError() from None


def _detached(event):
    """One short transaction independent of a rolled-back request transaction."""
    try:
        from sqlalchemy.orm import Session
        with SessionLocal() as probe:
            engine = probe.get_bind()
        # Retain this physical connection until its temporary SQLite timeout is reset.
        with engine.connect() as connection:
            sqlite = connection.dialect.name == 'sqlite'
            old_timeout = connection.exec_driver_sql('PRAGMA busy_timeout').scalar() if sqlite else None
            connection.commit()
            try:
                with connection.begin():
                    if sqlite: connection.exec_driver_sql('PRAGMA busy_timeout=1000')
                    else:
                        connection.exec_driver_sql("SET LOCAL statement_timeout='1000ms'")
                        connection.exec_driver_sql("SET LOCAL lock_timeout='500ms'")
                    with Session(bind=connection, join_transaction_mode='rollback_only') as db:
                        append_event(db,event); db.commit()
            finally:
                connection.rollback()
                if sqlite:
                    connection.exec_driver_sql(f'PRAGMA busy_timeout={int(old_timeout)}')
                    connection.commit()
        return True
    except Exception:
        failed('storage'); return False


def best_effort_outcome(event):
    # Used only where access is already denied, or logout must clear cookies regardless.
    if not DENIAL_SLOTS.acquire(blocking=False): failed('saturated'); return False
    try: return _detached(event)
    finally: DENIAL_SLOTS.release()


async def denial(kind, *, actor_user_id=None, error_code=None):
    if not DENIAL_SLOTS.acquire(blocking=False): failed('saturated'); return False
    try:
        event = make_event(kind,status='denied',actor_type='user' if actor_user_id else 'anonymous',
            actor_user_id=actor_user_id,error_code=error_code)
        from app.documents.io_tasks import drain_task
        return await drain_task(asyncio.create_task(asyncio.to_thread(_detached,event)))
    except Exception:
        failed('invalid'); return False
    finally: DENIAL_SLOTS.release()


def role_links(actor, subject, old, new):
    context = diagnostics.capture_context()
    event = build_event('admin.role_changed',level='INFO',status='success',actor_type='user',
        actor_user_id=actor,subject_user_id=subject,metadata={'old_role':old,'new_role':new},
        **({k:getattr(context,k) for k in ('correlation_id','request_id','instance_id')} if context else {}))
    serialize_event(event)
    return dict(id=event.event_id,diagnostic_correlation_id=event.correlation_id,request_id=event.request_id,
        instance_id=event.instance_id,diagnostic_schema_version=1,created_at=event.created_at)


def anonymize(db, user_id):
    """Only the offline purge caller may mutate known identity/link fields."""
    from sqlalchemy import or_
    previous = db.info.get('security_purge')
    db.info['security_purge'] = _PURGE_TOKEN
    try:
        rows = db.scalars(select(SecurityAuditEvent).where(or_(SecurityAuditEvent.actor_user_id==user_id,
            SecurityAuditEvent.subject_user_id==user_id)).with_for_update())
        for row in rows:
            data = json.loads(row.envelope)
            for name in ('actor_user_id','subject_user_id','user_id'):
                if data.get(name) == user_id: data[name] = None
            for name in ('correlation_id','request_id','instance_id','parent_event_id','sequence',
                         'generation_run_id','conversation_id','project_id','usage_event_id'):
                data[name] = None
            # Revalidate structural transformation; no textual replacement or metadata additions.
            checked = parse_event(data)
            row.envelope = serialize_event(checked)
            row.actor_user_id = checked.actor_user_id; row.subject_user_id = checked.subject_user_id
            row.diagnostic_correlation_id = row.request_id = row.instance_id = None
        db.flush()
    finally:
        if previous is None: db.info.pop('security_purge',None)
        else: db.info['security_purge'] = previous


# Append-only application boundary; raw DBA SQL is not a tamper-proof store.
from sqlalchemy import event as sql_event, inspect as sql_inspect
from sqlalchemy.orm import Session, object_session
_PURGE_TOKEN = object()

@sql_event.listens_for(SecurityAuditEvent, 'before_update')
def _protect_update(_mapper, _connection, target):
    session = object_session(target)
    if session.info.get('security_purge') is not _PURGE_TOKEN: raise SecurityAuditError()
    allowed = {'envelope','actor_user_id','subject_user_id','diagnostic_correlation_id','request_id','instance_id'}
    if any(attribute.history.has_changes() and attribute.key not in allowed for attribute in sql_inspect(target).attrs):
        raise SecurityAuditError()

@sql_event.listens_for(SecurityAuditEvent, 'before_delete')
def _protect_delete(*_): raise SecurityAuditError()

@sql_event.listens_for(Session, 'do_orm_execute')
def _protect_bulk(state):
    if (state.is_update or state.is_delete) and getattr(getattr(state.statement,'table',None),'name',None) == 'security_audit_events':
        raise SecurityAuditError()
