"""Bounded, process-local Memory jobs; one in-flight extraction per user."""
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace

from app.chat.memory import MemorySource, should_extract_memory
from app.core.observability import log_technical_event
from app.core.diagnostic_context import DiagnosticContext, capture_context, diagnostic_scope
from app.core.agent_diagnostics import emit


@dataclass(frozen=True)
class MemoryJob:
    run_id: str
    user_id: str
    conversation_id: str
    correlation_id: str
    text: str
    source: MemorySource | None = None
    diagnostic_context: DiagnosticContext | None = None


MemoryProcessor = Callable[[MemoryJob], Awaitable[None]]


class MemoryTaskManager:
    def __init__(self, *, concurrency: int = 2, queue_limit: int = 32):
        if concurrency < 1 or queue_limit < 1:
            raise ValueError('Memory limits must be positive')
        self.concurrency = concurrency
        self.queue_limit = queue_limit
        self._pending: list[tuple[MemoryJob, MemoryProcessor]] = []
        self._active: dict[str, tuple[MemoryJob, asyncio.Task]] = {}
        self._closed = False

    @staticmethod
    def _log(event: str, job: MemoryJob, **fields):
        with suppress(Exception), diagnostic_scope(job.diagnostic_context):
            log_technical_event('warning', event, run_id=job.run_id,
                correlation_id=job.correlation_id, user_id=job.user_id, **fields)

    def start(self):
        if self._active or self._pending:
            raise RuntimeError('Memory jobs are still active')
        self._closed = False

    def has_conversation_jobs(self, user_id: str, conversation_id: str) -> bool:
        return any(job.user_id == user_id and job.conversation_id == conversation_id
            for job, _ in [*self._pending, *self._active.values()])

    def submit(self, job: MemoryJob, process: MemoryProcessor) -> bool:
        if job.diagnostic_context is None:
            job = replace(job, diagnostic_context=capture_context())
        if not should_extract_memory(job.text):
            self._log('MEMORY_JOB_SKIPPED',job,result='not_extractable')
            return False
        if job.run_id in self._active or any(item.run_id == job.run_id for item, _ in self._pending):
            self._log('MEMORY_JOB_SKIPPED',job,result='duplicate')
            return False
        if self._closed or len(self._pending) >= self.queue_limit:
            self._log('MEMORY_JOB_SKIPPED', job, result='shutdown' if self._closed else 'queue_full')
            return False
        self._pending.append((job, process))
        with diagnostic_scope(job.diagnostic_context):
            emit('MEMORY_JOB_QUEUED',queue_depth=len(self._pending))
        self._pump()
        return True

    def _pump(self):
        while len(self._active) < self.concurrency:
            users = {job.user_id for job, _ in self._active.values()}
            index = next((i for i, (job, _) in enumerate(self._pending) if job.user_id not in users), None)
            if index is None:
                return
            job, process = self._pending.pop(index)
            task = asyncio.create_task(self._run(job, process), name=f'memory:{job.run_id}')
            self._active[job.run_id] = (job, task)

    async def _run(self, job: MemoryJob, process: MemoryProcessor):
        with diagnostic_scope(job.diagnostic_context):
            await self._run_scoped(job, process)

    async def _run_scoped(self, job: MemoryJob, process: MemoryProcessor):
        try:
            await process(job)
        except asyncio.CancelledError:
            self._log('MEMORY_JOB_CANCELLED', job, result='cancelled')
        except Exception as error:
            self._log('MEMORY_JOB_FAILED', job, exception_type=type(error).__name__)
        finally:
            self._active.pop(job.run_id, None)
            self._pump()

    async def drain(self):
        while self._active:
            await asyncio.wait([task for _, task in self._active.values()])

    async def shutdown(self, *, grace_seconds: float = 1.0):
        self._closed = True
        try:
            await asyncio.wait_for(self.drain(), timeout=grace_seconds)
        except TimeoutError:
            for job, _ in self._pending:
                self._log('MEMORY_JOB_SKIPPED', job, result='shutdown')
            self._pending.clear()
            tasks = [task for _, task in self._active.values()]
            for task in tasks:
                task.cancel()
            # M.2 drains a running SQL transaction before acknowledging cancellation.
            await asyncio.gather(*tasks, return_exceptions=True)


memory_task_manager = MemoryTaskManager()
