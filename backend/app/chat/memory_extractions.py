"""Durable, conservative dispatch receipts; no automatic retry of AI attempts."""
from datetime import timezone

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.chat.memory import resolve_memory_source
from app.core.models import GenerationRun, MemoryExtractionRun, utc_now
from app.core.migrations import SCHEMA_MIGRATIONS
from app.core.agent_diagnostics import emit


MIGRATION_VERSION = "20261217_02_memory_extraction_runs"


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def claim_memory_extraction(db, user_id: str, run_id: str, *, provider_available: bool = True, expected_source=None) -> bool:
    source = resolve_memory_source(db, user_id, run_id, lock=True)
    if expected_source is not None and source != expected_source:
        raise ValueError("Memory source changed")
    cutoff = db.scalar(select(SCHEMA_MIGRATIONS.c.applied_at).where(SCHEMA_MIGRATIONS.c.version == MIGRATION_VERSION))
    if cutoff is None:
        raise ValueError("Memory extraction migration is not confirmed")
    created = db.scalar(select(GenerationRun.created_at).where(GenerationRun.id == run_id))
    reason = "LEGACY_HISTORY_UNKNOWN" if _utc(created) <= _utc(cutoff) else (
        None if provider_available else "PROVIDER_UNAVAILABLE")
    insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    now = utc_now()
    claimed = db.scalar(insert(MemoryExtractionRun).values(
        generation_run_id=run_id, user_id=user_id, status="skipped" if reason else "processing",
        created_at=now, started_at=None if reason else now, finished_at=now if reason else None,
        error_code=reason,
    ).on_conflict_do_nothing(index_elements=["generation_run_id"]).returning(MemoryExtractionRun.generation_run_id))
    db.commit()  # A confirmed durable claim is required before any AI dispatch.
    if claimed is None or reason:
        emit('MEMORY_EXTRACTION_SKIPPED',status='skipped',reason='duplicate' if claimed is None else
            'legacy_history_unknown' if reason=='LEGACY_HISTORY_UNKNOWN' else 'provider_unavailable')
    return claimed is not None and reason is None


def finish_memory_extraction(db, user_id: str, run_id: str, status: str, error_code: str | None = None) -> None:
    # Caller commits this transition in the same transaction as the Memory patch.
    result = db.execute(update(MemoryExtractionRun).where(
        MemoryExtractionRun.generation_run_id == run_id, MemoryExtractionRun.user_id == user_id,
        MemoryExtractionRun.status == "processing",
    ).values(status=status, error_code=error_code, finished_at=utc_now()))
    if result.rowcount != 1:
        raise ValueError("Memory extraction no longer owns processing state")


def interrupt_memory_extractions(db) -> int:
    """Startup only, before accepting any tasks in the single backend process."""
    result = db.execute(update(MemoryExtractionRun).where(MemoryExtractionRun.status == "processing").values(
        status="interrupted", error_code="PROCESS_RESTARTED", finished_at=utc_now()))
    db.commit()
    return result.rowcount
