"""Bounded process-local clocks; missing/recovered creation is never inferred from UTC rows."""
from collections import OrderedDict
from contextlib import nullcontext
from threading import Lock
import time
from app.core import agent_diagnostics as diagnostic,diagnostic_context as dc
from app.providers.call_diagnostics import passive

_CREATED=OrderedDict()
_LOCK=Lock()


@passive
def changed(run,previous=None,*,created=False,recovered=False):
    key=(run.user_id,run.id);now=time.perf_counter();elapsed=None
    with _LOCK:
        if created:
            if key in _CREATED:return
            _CREATED[key]=now
            while len(_CREATED)>1024:_CREATED.popitem(last=False)
        if recovered:_CREATED.pop(key,None)
        elif key in _CREATED:elapsed=(now-_CREATED[key])*1000
        if run.status not in {'queued','running'}:_CREATED.pop(key,None)
    current=dc.capture_context()
    same=current is not None and current.user_id in (None,run.user_id) and current.generation_run_id in (None,run.id)
    same=same and (current.correlation_id==run.diagnostic_correlation_id if run.diagnostic_correlation_id else not recovered)
    links=dict(user_id=run.user_id,generation_run_id=run.id,conversation_id=run.conversation_id,usage_event_id=None,
        correlation_id=run.diagnostic_correlation_id or (current.correlation_id if same else None))
    with nullcontext() if same else dc.diagnostic_scope(None):
        diagnostic.emit('GENERATION_STATE_CHANGED',status=run.status.value if hasattr(run.status,'value') else run.status,
            error_code=run.error_code,entity_links=links,previous_status=previous.value if hasattr(previous,'value') else previous,
            run_elapsed_ms=elapsed,recovery='orphan' if recovered else 'none')
