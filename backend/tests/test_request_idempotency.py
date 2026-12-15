import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app.chat import chat_attachments
from app.providers import chat_providers
from app.generation import generation_routes
from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.main import app
from app.core.models import AIUsageEvent, Attachment, GenerationRun, GenerationRunStatus, Message
from app.core.observability import drain_observability_writes
from app.documents.storage import LocalFileStorage


def test_concurrent_request_id_reuses_messages_run_provider_and_usage(authenticated_client, monkeypatch, tmp_path):
	conversation_id = authenticated_client.post(
		"/api/conversations", json={"title": "Concurrent delivery"},
	).json()["conversation"]["id"]
	request_id = f"concurrent-{uuid4().hex}"
	first_saving = asyncio.Event()
	second_entered = asyncio.Event()
	sessions = []
	requests_seen = set()
	original_request_id = generation_routes._request_id
	# Contention must fail immediately in the broken implementation, without blocking the event loop.
	request_engine = create_engine(settings.database_url, connect_args={"check_same_thread": False})
	request_sessions = sessionmaker(bind=request_engine, autoflush=False, expire_on_commit=False)

	@event.listens_for(request_sessions, "before_flush")
	def fail_write_contention_immediately(db, _context, _instances):
		db.connection().exec_driver_sql("PRAGMA busy_timeout=0")

	@event.listens_for(request_sessions, "after_flush_postexec")
	def restore_read_timeout(db, _context):
		db.connection().exec_driver_sql("PRAGMA busy_timeout=5000")

	async def request_db():
		with request_sessions() as db:
			sessions.append(db)
			yield db

	def observe_request(request):
		requests_seen.add(id(request))
		if len(requests_seen) == 2:
			second_entered.set()
		return original_request_id(request)

	class GatedStorage(LocalFileStorage):
		async def save(self, key, content, content_type):
			first_saving.set()
			await asyncio.wait_for(second_entered.wait(), timeout=5)
			await super().save(key, content, content_type)

	class CountingCompletions:
		calls = 0

		async def create(self, **kwargs):
			assert kwargs["stream"] is True
			self.calls += 1

			async def chunks():
				yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Only once"))])
				yield SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2))

			return chunks()

	storage = GatedStorage(tmp_path)
	completions = CountingCompletions()
	monkeypatch.setattr(chat_attachments, "get_file_storage", lambda: storage)
	monkeypatch.setattr(generation_routes, "_request_id", observe_request)
	monkeypatch.setattr(chat_providers, "client", SimpleNamespace(chat=SimpleNamespace(completions=completions)))
	monkeypatch.setitem(app.dependency_overrides, get_db, request_db)

	async def scenario():
		headers = dict(authenticated_client.headers)
		headers["X-Request-ID"] = request_id
		async with (
			httpx.AsyncClient(transport=httpx.ASGITransport(app, raise_app_exceptions=False), base_url="http://testserver",
				cookies=dict(authenticated_client.cookies), headers=headers) as first_client,
			httpx.AsyncClient(transport=httpx.ASGITransport(app, raise_app_exceptions=False), base_url="http://testserver",
				cookies=dict(authenticated_client.cookies), headers=headers) as second_client,
		):
			url = f"/api/conversations/{conversation_id}/stream"
			first = asyncio.create_task(first_client.post(
				url, data={"prompt": "Generate once"}, files={"files": ("note.txt", b"Shared input", "text/plain")},
			))
			try:
				await asyncio.wait_for(first_saving.wait(), timeout=5)
				second = asyncio.create_task(second_client.post(
					url, data={"prompt": "Generate once"}, files={"files": ("note.txt", b"Shared input", "text/plain")},
				))
				return await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
			finally:
				second_entered.set()
				if not first.done():
					first.cancel()
				await asyncio.gather(first, return_exceptions=True)

	try:
		responses = authenticated_client.portal.call(scenario)
	finally:
		request_engine.dispose()
	assert len(sessions) == 2 and sessions[0] is not sessions[1]
	assert [response.status_code for response in responses] == [200, 200]
	events = [[json.loads(line) for line in response.text.splitlines() if line] for response in responses]
	assert all(stream[0]["type"] == "meta" and stream[-1]["type"] == "done" for stream in events)
	for key in ("conversationId", "conversationTitle", "assistantMessageId", "generationRunId", "requestId"):
		assert events[0][0][key] == events[1][0][key]
	assert events[0][0]["userMessage"]["id"] == events[1][0]["userMessage"]["id"]
	assert [item["id"] for item in events[0][0]["userMessage"]["attachments"]] == [
		item["id"] for item in events[1][0]["userMessage"]["attachments"]
	]
	assert all(stream[-1]["message"]["content"] == "Only once" for stream in events)
	assert completions.calls == 1
	authenticated_client.portal.call(drain_observability_writes)
	with SessionLocal() as db:
		messages = list(db.scalars(select(Message).where(Message.conversation_id == conversation_id)))
		runs = list(db.scalars(select(GenerationRun).where(GenerationRun.conversation_id == conversation_id)))
		usage = list(db.scalars(select(AIUsageEvent).where(AIUsageEvent.correlation_id == request_id)))
		attachments = list(db.scalars(select(Attachment).where(Attachment.conversation_id == conversation_id)))
		assert sorted(message.role for message in messages) == ["assistant", "user"]
		assert len(runs) == 1 and runs[0].status == GenerationRunStatus.COMPLETED
		assert len(usage) == 1 and usage[0].purpose == "chat" and usage[0].status == "success"
		assert (usage[0].input_tokens, usage[0].output_tokens) == (10, 2)
		assert len(attachments) == 1
		assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()} == {attachments[0].storage_key}
