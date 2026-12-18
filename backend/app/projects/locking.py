"""Per-project gates for the supported single-process backend.

Acquire the conversation gate first (if needed), then projects by sorted id.
Project lifecycle operations never acquire conversation gates.
"""
from contextlib import AsyncExitStack, asynccontextmanager

from app.generation.generation_tasks import generation_task_manager


@asynccontextmanager
async def serialize_projects(user_id: str, *project_ids: str | None):
	async with AsyncExitStack() as stack:
		for project_id in sorted({value for value in project_ids if value is not None}):
			await stack.enter_async_context(generation_task_manager.serialize_request(user_id, f"project:{project_id}"))
		yield


@asynccontextmanager
async def project_transaction(db, user_id: str, *project_ids: str | None):
	async with serialize_projects(user_id, *project_ids):
		try:
			yield
		except BaseException:
			# Release database locks before waking the next project operation,
			# including validation failures and cancellation.
			db.rollback()
			raise
