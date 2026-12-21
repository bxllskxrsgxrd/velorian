"""Bounded dependency diagnostics, independent of paid AI and the request DB pool."""
import asyncio
import os
from datetime import datetime, timezone

from prometheus_client import Gauge
from sqlalchemy import create_engine, select, func, text
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.models import AIBudgetDay, AIBudgetReservation

DEPENDENCY = Gauge('velorian_dependency_ready', 'Last dependency probe', ['dependency'])
INITIALIZED = Gauge('velorian_initialized', 'Startup complete and not shutting down')
HOLD = Gauge('velorian_recovery_hold', 'Persistent AI recovery prohibition')
PAID = Gauge('velorian_paid_ai_enabled', 'Configured AI switch (hold still overrides)')
SPENT = Gauge('velorian_ai_spent_units', 'Current UTC app expense, 1 unit = 1e-8 USD')
RESERVED = Gauge('velorian_ai_reserved_units', 'Current UTC app reserved, 1 unit = 1e-8 USD')
UNKNOWN = Gauge('velorian_ai_budget_unknown', 'Current UTC app blocked by unknown legacy spend')
RESERVATIONS = Gauge('velorian_ai_reservations', 'Durable reservation count, all UTC days', ['state'])
ACTIVE = Gauge('velorian_active_operations', 'Process local operation count', ['operation'])

_engine = None
_probe_task = None


def _diagnostic_engine():
    global _engine
    if _engine is None:
        args = {'check_same_thread': False} if settings.database_url.startswith('sqlite') else {
            'connect_timeout': 1, 'options': '-cstatement_timeout=1000 -clock_timeout=500'}
        _engine = create_engine(settings.database_url, poolclass=NullPool, connect_args=args)
    return _engine


def _database_snapshot():
    with _diagnostic_engine().connect() as db:
        db.execute(text('SELECT 1'))
        day = datetime.now(timezone.utc).date().isoformat()
        row = db.execute(select(AIBudgetDay.spent_units, AIBudgetDay.reserved_units,
            AIBudgetDay.blocked_unknown).where(AIBudgetDay.day == day, AIBudgetDay.subject == 'app')).first()
        counts = dict(db.execute(select(AIBudgetReservation.state, func.count()).group_by(AIBudgetReservation.state)).all())
    SPENT.set(row[0] if row else 0)
    RESERVED.set(row[1] if row else 0)
    UNKNOWN.set(int(row[2]) if row else 0)
    for state in ('reserved', 'dispatching', 'sent', 'settled', 'unknown', 'released'):
        RESERVATIONS.labels(state).set(counts.get(state, 0))


def _storage_probe():
    if settings.file_storage_driver == 'local':
        if not settings.upload_dir.is_dir() or not os.access(settings.upload_dir, os.R_OK | os.W_OK):
            raise OSError('Local storage unavailable')
        return
    import boto3
    from botocore.config import Config
    client = boto3.client('s3', endpoint_url=settings.s3_endpoint or None,
        region_name=settings.s3_region, aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        config=Config(connect_timeout=1, read_timeout=1, retries={'total_max_attempts': 1}))
    try:
        client.head_bucket(Bucket=settings.s3_bucket)
    finally:
        client.close()


async def _probe():
    async def check(name, call):
        try:
            await asyncio.to_thread(call)
            DEPENDENCY.labels(name).set(1)
            return True
        except Exception:
            DEPENDENCY.labels(name).set(0)
            return False
    return all(await asyncio.gather(check('database', _database_snapshot), check('storage', _storage_probe)))


async def ready(initialized):
    global _probe_task
    INITIALIZED.set(int(initialized))
    if not initialized:
        return False
    # A slow DNS/kernel call retains the only probe slot; repeated polls do not
    # create an unbounded queue of threads. Never cancel ownership on timeout.
    if _probe_task is None or _probe_task.done():
        _probe_task = asyncio.create_task(_probe())
    try:
        return await asyncio.wait_for(asyncio.shield(_probe_task), timeout=3)
    except TimeoutError:
        DEPENDENCY.labels('database').set(0)
        DEPENDENCY.labels('storage').set(0)
        return False


def runtime_metrics():
    from app.chat.memory_tasks import memory_task_manager
    from app.generation.generation_tasks import generation_task_manager
    from app.documents import processing
    HOLD.set(int(settings.recovery_hold_active))
    PAID.set(int(settings.ai_paid_calls_enabled))
    ACTIVE.labels('generations').set(len(generation_task_manager.live_run_ids()))
    ACTIVE.labels('memory_active').set(len(memory_task_manager._active))
    ACTIVE.labels('memory_queued').set(len(memory_task_manager._pending))
    ACTIVE.labels('files').set(processing._active)
