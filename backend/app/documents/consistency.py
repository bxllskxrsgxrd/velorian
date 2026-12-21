"""Single-backend-process reference leases and conservative object compensation."""
import threading
from contextlib import contextmanager
from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session
from app.core.database import SessionLocal
from app.core.errors import AppError
from app.core.models import Attachment, KnowledgeItem
from app.core.observability import log_technical_event
from app.documents.io_tasks import run_blocking

_mutex = threading.Lock()
_writers = {}
_deleting = set()
_retired = set()  # Immutable server-generated keys cannot be republished after deletion.
_FIELDS = {Attachment: ('storage_key',), KnowledgeItem: ('storage_key', 'current_storage_key')}


@event.listens_for(Session, 'before_flush')
def _reference_writes(db, flush_context, instances):
    keys = set()
    for row in db.new.union(db.dirty):
        for field in _FIELDS.get(type(row), ()):
            history = inspect(row).attrs[field].history
            keys.update(value for value in history.added if value)
    held = db.info.setdefault('storage_reference_leases', set())
    keys -= held
    with _mutex:
        if keys.intersection(_deleting | _retired):
            raise AppError(409, 'STORAGE_REFERENCE_BUSY', 'Объект хранилища изменяется; повторите операцию')
        for key in keys:
            _writers[key] = _writers.get(key, 0) + 1
        held.update(keys)


@event.listens_for(Session, 'after_transaction_end')
def _release_writes(db, transaction):
    if transaction.parent is not None:
        return
    with _mutex:
        for key in db.info.pop('storage_reference_leases', set()):
            count = _writers[key] - 1
            if count:
                _writers[key] = count
            else:
                del _writers[key]


@contextmanager
def deleting_keys(keys):
    keys = set(keys)
    with _mutex:
        owned = {key for key in keys if key not in _deleting and not _writers.get(key)}
        _deleting.update(owned)
    try:
        yield owned
    finally:
        with _mutex:
            _deleting.difference_update(owned)


def referenced_keys(db, keys=None, *, exclude_knowledge_id=None):
    found = set()
    for model, fields in _FIELDS.items():
        for field in fields:
            column = getattr(model, field)
            query = select(column).where(column.is_not(None), column != '')
            if keys is not None:
                query = query.where(column.in_(keys))
            if model is KnowledgeItem and exclude_knowledge_id is not None:
                query = query.where(model.id != exclude_knowledge_id)
            found.update(db.scalars(query))
    return found


def retire_keys(keys):
    with _mutex:
        _retired.update(keys)


async def compensate(files, *, session_factory=None):
    """Only explicit candidate keys, never an orphan scan. Unknown means retain."""
    factory = session_factory or SessionLocal
    by_key = {key: storage for storage, key in files if key}
    with deleting_keys(by_key) as owned:
        if owned != set(by_key):
            log_technical_event('warning', 'STORAGE_COMPENSATION_RETAINED', result='active_reference_writer')
        if not owned:
            return
        def verify():
            with factory() as db:
                return referenced_keys(db, owned)
        try:
            referenced = await run_blocking(verify)
        except Exception as error:
            log_technical_event('warning', 'STORAGE_COMPENSATION_RETAINED',
                result='verification_unavailable', exception_type=type(error).__name__)
            return
        for key in owned:
            if key in referenced:
                log_technical_event('info', 'STORAGE_COMPENSATION_RETAINED', result='persisted_reference')
                continue
            try:
                retire_keys([key])  # A failed acknowledgement may still mean deletion.
                await by_key[key].delete(key)
            except Exception as error:
                log_technical_event('warning', 'STORAGE_COMPENSATION_FAILED',
                    result='object_retained_or_unknown', exception_type=type(error).__name__)
