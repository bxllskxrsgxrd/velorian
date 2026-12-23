"""Bounded aggregate v1 milestones through the existing JSONL writer, never business receipts."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from inspect import iscoroutinefunction
from time import perf_counter
from app.core import diagnostic_context as dc
from app.core.event_catalog import APP_ERROR_CODES
from app.core.event_contracts import build_event,serialize_event

_CURRENT = ContextVar('agent_measurements',default=None)


def emit(kind, *, status='success', error_code=None, duration_ms=None, usage_event_id=None, entity_links=None, **metadata):
    try:
        from app.core.observability import structured_logger,TECHNICAL_EVENTS,_event_policy
        links=dc.event_links() or {}
        if entity_links:links.update(entity_links)
        if usage_event_id is not None:links['usage_event_id']=usage_event_id
        policy=_event_policy()
        event=build_event(kind,level='ERROR' if status=='error' else 'WARNING' if status in {'cancelled','skipped'} else 'INFO',
            status=status,error_code=error_code,duration_ms=duration_ms,subject_user_id=links.get('user_id'),
            metadata=metadata,policy=policy,**links)
        encoded=serialize_event(event,policy=policy)
        try:TECHNICAL_EVENTS.labels(kind,event.level).inc()
        except Exception:pass
        structured_logger.log({'INFO':20,'WARNING':30,'ERROR':40}[event.level],encoded)
        if links and structured_logger.isEnabledFor({'INFO':20,'WARNING':30,'ERROR':40}[event.level]):
            dc.event_submitted(event.event_id)
    except Exception:pass


def note(*,status=None,**values):
    try:
        state=_CURRENT.get()
        if state is not None:
            state['metadata'].update(values)
            if status is not None:state['status']=status
    except Exception:pass


def count(**values):
    try:
        state=_CURRENT.get()
        if state is not None:
            for key,value in values.items():state['metadata'][key]=state['metadata'].get(key,0)+value
    except Exception:pass


def measurements():
    state=_CURRENT.get()
    values=dict(state['metadata']) if state else {}
    if values.get('unknown_write_count',0):
        values.pop('applied_count',None)
        if not values.get('stale_count',0):values.pop('stale_count',None)
    return values


@contextmanager
def _span(start,finish):
    state={'status':'success','metadata':{}}
    token=_CURRENT.set(state);started=perf_counter()
    with dc.diagnostic_scope(dc.capture_context()):
        if start:emit(start,status='started')
        try:
            yield
        except BaseException as error:
            status='cancelled' if isinstance(error,asyncio.CancelledError) else 'error'
            try:code=getattr(error,'code',None)
            except Exception:code=None
            code=code if type(code) is str and code in APP_ERROR_CODES else 'INTERNAL_ERROR'
            metadata={k:v for k,v in measurements().items() if k!='applied_count'}
            emit(finish,status=status,error_code=code,
                duration_ms=(perf_counter()-started)*1000,**metadata)
            raise
        else:
            metadata={k:v for k,v in measurements().items() if state['status']=='success' or k!='applied_count'}
            emit(finish,status=state['status'],duration_ms=(perf_counter()-started)*1000,**metadata)
        finally:_CURRENT.reset(token)


def trace(start,finish):
    def decorate(function):
        if iscoroutinefunction(function):
            @wraps(function)
            async def asynchronous(*args,**kwargs):
                with _span(start,finish):return await function(*args,**kwargs)
            return asynchronous
        @wraps(function)
        def synchronous(*args,**kwargs):
            with _span(start,finish):return function(*args,**kwargs)
        return synchronous
    return decorate
