"""Task-local, server-owned diagnostic values. Never an authorization or billing identity."""
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from functools import wraps
from uuid import UUID, uuid4

from app.core.event_contracts import INSTANCE_ID


@dataclass(frozen=True)
class DiagnosticContext:
    correlation_id: str
    request_id: str | None = None
    user_id: str | None = None
    generation_run_id: str | None = None
    conversation_id: str | None = None
    project_id: str | None = None
    usage_event_id: str | None = None
    parent_event_id: str | None = None
    instance_id: str = INSTANCE_ID

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if value is not None:
                try:
                    valid = type(value) is str and str(UUID(value)) == value and UUID(value).int != 0
                except (ValueError, TypeError, AttributeError):
                    valid = False
                if not valid:
                    raise ValueError("diagnostic_identifier")

    @classmethod
    def for_request(cls) -> "DiagnosticContext":
        return cls(correlation_id=str(uuid4()), request_id=str(uuid4()))


@dataclass(frozen=True)
class _Cursor:
    sequence: int = 0
    parent_event_id: str | None = None


_CURRENT: ContextVar[DiagnosticContext | None] = ContextVar("diagnostic_context", default=None)
_CURSOR: ContextVar[_Cursor] = ContextVar("diagnostic_event_cursor", default=_Cursor())


def current_context() -> DiagnosticContext | None:
    return _CURRENT.get()


def capture_context() -> DiagnosticContext | None:
    current = current_context()
    return replace(current, parent_event_id=_CURSOR.get().parent_event_id) if current else None


@contextmanager
def diagnostic_scope(context: DiagnosticContext | None) -> Iterator[DiagnosticContext | None]:
    """Explicitly fork a local sequence, also clearing inherited state for context-less jobs."""
    token = _CURRENT.set(context)
    cursor_token = _CURSOR.set(_Cursor(parent_event_id=context.parent_event_id if context else None))
    try:
        yield context
    finally:
        _CURSOR.reset(cursor_token)
        _CURRENT.reset(token)


def bind_entities(**links: str | None) -> DiagnosticContext | None:
    current = current_context()
    if current is None:
        return None
    updated = replace(current, **links)
    _CURRENT.set(updated)
    return capture_context()


def event_links() -> dict[str, object] | None:
    context = capture_context()
    if context is None:
        return None
    return {**{field.name: getattr(context, field.name) for field in fields(context)},
            "sequence": _CURSOR.get().sequence}


def event_submitted(event_id: str) -> None:
    cursor = _CURSOR.get()
    _CURSOR.set(_Cursor(cursor.sequence + 1, event_id))


async def contextualize_stream(iterator: AsyncIterator, context: DiagnosticContext | None) -> AsyncIterator:
    # The existing timeout driver resumes anext in a fresh task and closes in
    # another task. Tokens must never span yield or be reset in a different Context.
    cursor = _Cursor(parent_event_id=context.parent_event_id if context else None)
    try:
        while True:
            with diagnostic_scope(context):
                _CURSOR.set(cursor)
                try:
                    item = await anext(iterator)
                except StopAsyncIteration:
                    return
                finally:
                    cursor = _CURSOR.get()
            yield item
    finally:
        with diagnostic_scope(context):
            _CURSOR.set(cursor)
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()


def diagnostic_attempt_stream(function):
    """A provider attempt has a separate usage identity; the business call uses this same UUID."""
    @wraps(function)
    async def stream(*args, **kwargs):
        context = capture_context()
        if context is not None:
            context = replace(context, usage_event_id=str(uuid4()))
        async with aclosing(contextualize_stream(function(*args, **kwargs), context)) as iterator:
            async for part in iterator:
                yield part
    return stream


def attempt_usage_id() -> str:
    context = current_context()
    return context.usage_event_id if context and context.usage_event_id else str(uuid4())


def diagnostic_completion(function):
    """Keep the existing event_id and all budget inputs; scope only diagnostic attribution."""
    @wraps(function)
    async def completion(*args, **kwargs):
        context = capture_context()
        if context is not None:
            context = replace(context, usage_event_id=kwargs["event_id"])
        with diagnostic_scope(context):
            return await function(*args, **kwargs)
    return completion
