"""Test-only observer around the existing release mock; never copied to production images."""
from release_fixture import app, engine, asyncio, Counter, Gauge

# LOG.7 test-only observation; no payload logging or production hooks.
import threading
from contextlib import asynccontextmanager,suppress
from sqlalchemy import event as sql_event
from prometheus_client import Histogram
LOOP=Histogram('acceptance_loop_lag_seconds','Controlled periodic event loop delay')
THREADS=Gauge('acceptance_threads','Live backend threads');THREADS.set_function(lambda:len(threading.enumerate()))
TASKS=Gauge('acceptance_tasks','Sampled asyncio tasks')
SQL=Counter('acceptance_logging_transactions_total','Commit attempts touching logging tables (before driver acknowledgement)')
@sql_event.listens_for(engine,'before_cursor_execute')
def _logging_sql(conn,cursor,statement,parameters,context,executemany):
    text=statement.upper().lstrip()
    if text.startswith(('INSERT','DELETE','UPDATE')) and any(name in text for name in ('ACTIVITY_EVENTS','SECURITY_AUDIT_EVENTS','AI_USAGE_EVENTS')):conn.info['log7_logging']=True
# SQLAlchemy dispatches this hook before the driver commit, not after acknowledgement.
@sql_event.listens_for(engine,'commit')
def _logging_commit(conn):
    if conn.info.pop('log7_logging',False):SQL.inc()
@sql_event.listens_for(engine,'rollback')
def _logging_rollback(conn):conn.info.pop('log7_logging',None)
_original_lifespan=app.router.lifespan_context
@asynccontextmanager
async def _observed_lifespan(application):
    async with _original_lifespan(application):
        async def sample():
            loop=asyncio.get_running_loop()
            while True:
                before=loop.time();await asyncio.sleep(.02);LOOP.observe(max(0,loop.time()-before-.02));TASKS.set(len(asyncio.all_tasks()))
        observer=asyncio.create_task(sample())
        try:yield
        finally:
            observer.cancel()
            with suppress(asyncio.CancelledError):await observer
app.router.lifespan_context=_observed_lifespan
