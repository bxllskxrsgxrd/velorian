"""Bounded, non-lossy compatibility for usage that must outlive the caller's DB transaction.

No telemetry queue, timeout/drop policy or detached unbounded backlog. Four owned tasks
at most; saturation backpressures the async producer before creating another task.
"""
import asyncio
from collections.abc import Awaitable, Callable

_pending: set[asyncio.Task] = set()
_loop = None
_slots = None


async def submit_usage(write: Callable[[], Awaitable[None]]) -> None:
    global _loop, _slots
    loop = asyncio.get_running_loop()
    if _loop is not loop:
        if _pending:
            raise RuntimeError("Usage writer belongs to another event loop")
        _loop, _slots = loop, asyncio.Semaphore(4)
    slots = _slots
    await slots.acquire()
    try:
        task = asyncio.create_task(write(), name="operational-ai-usage")
    except BaseException:
        slots.release()
        raise
    _pending.add(task)
    def finished(done):
        _pending.discard(done)
        slots.release()
        if not done.cancelled():
            done.exception()  # No unobserved callback failure or recursive logger.
    task.add_done_callback(finished)


async def drain_usage() -> None:
    from app.documents.io_tasks import drain_task
    while _pending:
        async def wait():
            await asyncio.gather(*tuple(_pending), return_exceptions=True)
        await drain_task(asyncio.create_task(wait()))
