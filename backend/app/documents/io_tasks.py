"""Keep ownership of document IO until the actual operation has finished."""
import asyncio
import anyio


async def drain_task(task):
    with anyio.CancelScope(shield=True):
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                cancelled = True
                if task.done():
                    break
            except Exception:
                if cancelled:
                    raise asyncio.CancelledError() from None
                raise
        if cancelled:
            if not task.cancelled():
                task.exception()  # Retrieve a late failure without replacing cancellation.
            raise asyncio.CancelledError()
        return result

async def run_blocking(call):
    return await drain_task(asyncio.create_task(asyncio.to_thread(call)))
