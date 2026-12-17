import asyncio
import json
from types import SimpleNamespace

from sqlalchemy import select

from app.chat import chat_context
from app.providers import chat_providers
from app.generation import generation_worker
from app.chat.chat_context import CHAT_PROMPT
from app.core.database import SessionLocal
from app.chat.memory_tasks import memory_task_manager
from app.chat.memory import read_user_memory
from app.chat.memory import upsert_project_memory
from app.core.models import GenerationRun, GenerationRunStatus


EMPTY_PATCH = {"project": {}, "preferences": {}, "decisions": []}


def test_memory_patch_commits_all_categories_once(authenticated_client, monkeypatch):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	async def patch(*_args, **_kwargs):
		return {"project": {"database": "SQLite"}, "preferences": {"language": "ru"}, "decisions": ["Use SQLite"]}
	monkeypatch.setattr(generation_worker, "_extract_memory_patch", patch)
	commits = []
	def factory():
		db = SessionLocal()
		original = db.commit
		def commit():
			commits.append(True)
			return original()
		db.commit = commit
		return db
	monkeypatch.setattr(generation_worker, "SessionLocal", factory)
	asyncio.run(generation_worker._extract_and_store_memory(user_id, "Запомни решение"))
	assert len(commits) == 1
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, user_id) == {"project": {"database": "SQLite"}, "preferences": {"language": "ru"}, "decisions": ["Use SQLite"]}


def test_memory_patch_rolls_back_new_and_updated_values(authenticated_client, monkeypatch):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as setup:
		upsert_project_memory(setup, user_id, "database", "Original")
	async def patch(*_args, **_kwargs):
		return {"project": {"database": "Changed", "new": "New"}, "preferences": {"language": "ru"}, "decisions": ["Decision"]}
	monkeypatch.setattr(generation_worker, "_extract_memory_patch", patch)
	def fail(*_args, **_kwargs):
		raise RuntimeError("synthetic failure")
	monkeypatch.setattr(generation_worker, "upsert_preference_memory", fail)
	asyncio.run(generation_worker._extract_and_store_memory(user_id, "Запомни решение"))
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, user_id) == {"project": {"database": "Original"}, "preferences": {}, "decisions": []}


def test_memory_patch_rolls_back_all_new_decisions(authenticated_client, monkeypatch):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	async def patch(*_args, **_kwargs):
		return {"project": {}, "preferences": {}, "decisions": ["First", "Second"]}
	monkeypatch.setattr(generation_worker, "_extract_memory_patch", patch)
	original = generation_worker.add_memory_decision
	def fail_second(db, owner, value, **kwargs):
		if value == "Second":
			raise RuntimeError("synthetic failure")
		return original(db, owner, value, **kwargs)
	monkeypatch.setattr(generation_worker, "add_memory_decision", fail_second)
	asyncio.run(generation_worker._extract_and_store_memory(user_id, "Запомни решение"))
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, user_id) == EMPTY_PATCH


def test_empty_memory_patch_does_not_commit(authenticated_client, monkeypatch):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	async def patch(*_args, **_kwargs):
		return EMPTY_PATCH
	monkeypatch.setattr(generation_worker, "_extract_memory_patch", patch)
	commits = []
	def factory():
		db = SessionLocal()
		original = db.commit
		def commit():
			commits.append(True)
			return original()
		db.commit = commit
		return db
	monkeypatch.setattr(generation_worker, "SessionLocal", factory)
	asyncio.run(generation_worker._extract_and_store_memory(user_id, "Запомни решение"))
	assert commits == []
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, user_id) == EMPTY_PATCH


def test_uncertain_memory_commit_is_not_retried(authenticated_client, monkeypatch, caplog):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	async def patch(*_args, **_kwargs):
		return {"project": {"database": "SQLite"}, "preferences": {"language": "ru"}, "decisions": []}
	monkeypatch.setattr(generation_worker, "_extract_memory_patch", patch)
	attempts = []
	def factory():
		db = SessionLocal()
		original = db.commit
		def ambiguous_commit():
			attempts.append(True)
			original()
			raise RuntimeError("lost acknowledgement")
		db.commit = ambiguous_commit
		return db
	monkeypatch.setattr(generation_worker, "SessionLocal", factory)
	asyncio.run(generation_worker._extract_and_store_memory(user_id, "Запомни решение"))
	assert len(attempts) == 1
	assert any("commit_outcome=unconfirmed" in record.getMessage() for record in caplog.records)
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, user_id)["project"] == {"database": "SQLite"}
		assert read_user_memory(fresh, user_id)["preferences"] == {"language": "ru"}


def test_memory_write_failure_keeps_completed_generation(authenticated_client, monkeypatch):
	message = "Проект теперь использует SQLite"
	completions = MemoryExtractionCompletions({message: {"project": {"database": "SQLite"}, "preferences": {}, "decisions": []}})
	monkeypatch.setattr(chat_providers, "client", FakeGroq(completions))
	def fail(*_args, **_kwargs):
		raise RuntimeError("synthetic memory failure")
	monkeypatch.setattr(generation_worker, "upsert_project_memory", fail)
	conversation_id = authenticated_client.post("/api/conversations", json={"title": "Memory failure"}).json()["conversation"]["id"]
	response = authenticated_client.post(f"/api/conversations/{conversation_id}/stream", data={"prompt": message})
	assert response.status_code == 200 and '"type": "done"' in response.text
	authenticated_client.portal.call(memory_task_manager.drain)
	assert len(completions.stream_calls) == len(completions.extraction_calls) == 1
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, authenticated_client.get("/api/auth/me").json()["user"]["id"]) == EMPTY_PATCH
		assert fresh.scalar(select(GenerationRun).where(GenerationRun.conversation_id == conversation_id)).status == GenerationRunStatus.COMPLETED


class MemoryExtractionCompletions:
	def __init__(self, patches: dict[str, dict] | None = None, failing_messages: set[str] | None = None):
		self.patches = patches or {}
		self.failing_messages = failing_messages or set()
		self.extraction_calls: list[dict] = []
		self.stream_calls: list[dict] = []

	async def create(self, **kwargs):
		if kwargs.get("stream", False):
			self.stream_calls.append(kwargs)
			async def chunks():
				yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Готово"))])
			return chunks()
		if "response_format" not in kwargs:
			return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=""))])
		self.extraction_calls.append(kwargs)
		user_message = kwargs["messages"][1]["content"]
		if user_message in self.failing_messages:
			raise RuntimeError("memory provider failed")
		return SimpleNamespace(
			choices=[SimpleNamespace(message=SimpleNamespace(
				content=json.dumps(self.patches.get(user_message, EMPTY_PATCH), ensure_ascii=False),
			))],
			usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5),
		)


class FakeGroq:
	def __init__(self, completions):
		self.chat = SimpleNamespace(completions=completions)


def test_opt_out_still_generates_chat_without_memory_ai_or_write(authenticated_client, monkeypatch):
	messages = (
		"Не запоминай, что я предпочитаю Python.",
		"Remember that I use React. Don't store this information.",
		"Забудь, что я предпочитаю длинные ответы.",
	)
	completions = MemoryExtractionCompletions({message: {
		"project": {"forbidden": "value"}, "preferences": {}, "decisions": [],
	} for message in messages})
	monkeypatch.setattr(chat_providers, "client", FakeGroq(completions))
	conversation_id = authenticated_client.post("/api/conversations", json={"title": "Opt out"}).json()["conversation"]["id"]
	for message in messages:
		response = authenticated_client.post(f"/api/conversations/{conversation_id}/stream", data={"prompt": message})
		assert response.status_code == 200
		assert '"type": "done"' in response.text
	authenticated_client.portal.call(memory_task_manager.drain)
	assert len(completions.stream_calls) == len(messages)
	assert completions.extraction_calls == []
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as db:
		assert read_user_memory(db, user_id) == EMPTY_PATCH
		assert all(run.status == GenerationRunStatus.COMPLETED for run in db.scalars(
			select(GenerationRun).where(GenerationRun.conversation_id == conversation_id),
		))


def test_memory_extraction_persists_project_preference_and_unique_decision(authenticated_client, monkeypatch, caplog):

	project_message = "Проект использует PostgreSQL как основную базу данных"
	preference_message = "Я всегда предпочитаю краткие ответы"
	decision_message = "Решили не добавлять Redux в проект"
	patches = {
		project_message: {"project": {"database": "PostgreSQL"}, "preferences": {}, "decisions": []},
		preference_message: {"project": {}, "preferences": {"response_style": "краткие ответы"}, "decisions": []},
		decision_message: {"project": {}, "preferences": {}, "decisions": ["Не добавлять Redux в проект"]},
	}
	completions = MemoryExtractionCompletions(patches)
	monkeypatch.setattr(chat_providers, "client", FakeGroq(completions))
	conversation_id = authenticated_client.post(
		"/api/conversations", json={"title": "Memory extraction"},
	).json()["conversation"]["id"]

	with caplog.at_level("INFO", logger="uvicorn.error"):
		for message in (project_message, preference_message, decision_message, decision_message):
			response = authenticated_client.post(
				f"/api/conversations/{conversation_id}/stream", data={"prompt": message},
			)
			assert response.status_code == 200
			authenticated_client.portal.call(memory_task_manager.drain)
			assert '"type": "done"' in response.text

	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as db:
		assert read_user_memory(db, user_id) == {
			"project": {"database": "PostgreSQL"},
			"preferences": {"response_style": "краткие ответы"},
			"decisions": ["Не добавлять Redux в проект"],
		}
	usage_logs = [record.getMessage() for record in caplog.records if "purpose=memory_extraction" in record.getMessage()]
	assert len(usage_logs) == 4
	assert all(
		"task_type=memory" in log
		and "prompt_version=memory_extraction:v1" in log
		and "reasoning_effort=low" in log
		for log in usage_logs
	)


def test_memory_extraction_gate_controls_ai_calls_and_uses_only_current_message(
	authenticated_client,
	monkeypatch,
	caplog,
):

	skipped_messages = (
		"ок",
		"спасибо",
		"давай",
		"продолжай",
		"понял",
		"Как работает замыкание в Python?",
		"Запомни branch-local RED-333",
		"Запомни branch-local BLUE-666",
	)
	extracted_messages = (
		"Мы решили использовать PostgreSQL",
		"Всегда отвечай мне коротко",
		"Проект теперь называется Velorian",
	)
	completions = MemoryExtractionCompletions()
	monkeypatch.setattr(chat_providers, "client", FakeGroq(completions))
	conversation_id = authenticated_client.post(
		"/api/conversations", json={"title": "Memory exclusions"},
	).json()["conversation"]["id"]
	with caplog.at_level("INFO", logger="uvicorn.error"):
		for message in skipped_messages:
			response = authenticated_client.post(
				f"/api/conversations/{conversation_id}/stream", data={"prompt": message},
			)
			assert response.status_code == 200
			authenticated_client.portal.call(memory_task_manager.drain)

		assert completions.extraction_calls == []
		assert not any("purpose=memory_extraction" in record.getMessage() for record in caplog.records)

		for expected_call_count, message in enumerate(extracted_messages, start=1):
			response = authenticated_client.post(
				f"/api/conversations/{conversation_id}/stream", data={"prompt": message},
			)
			assert response.status_code == 200
			authenticated_client.portal.call(memory_task_manager.drain)
			assert len(completions.extraction_calls) == expected_call_count

	assert len(completions.extraction_calls) == len(extracted_messages)
	for call, current_message in zip(completions.extraction_calls, extracted_messages, strict=True):
		assert call["messages"] == [
			{"role": "system", "content": generation_worker.MEMORY_EXTRACTION_PROMPT},
			{"role": "user", "content": current_message},
		]
		assert call["response_format"] == {"type": "json_object"}
		assert CHAT_PROMPT not in json.dumps(call["messages"], ensure_ascii=False)
	usage_logs = [record.getMessage() for record in caplog.records if "purpose=memory_extraction" in record.getMessage()]
	assert len(usage_logs) == len(extracted_messages)

	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as db:
		assert read_user_memory(db, user_id) == EMPTY_PATCH


def test_explicit_branch_local_memory_does_not_leak_to_sibling_context(authenticated_client, monkeypatch):

	branch_local_message = "В этой ветке мы решили использовать LocalCache для кэша"
	completions = MemoryExtractionCompletions({
		branch_local_message: {
			"project": {"cache": "LocalCache"},
			"preferences": {},
			"decisions": [],
		},
	})
	monkeypatch.setattr(chat_providers, "client", FakeGroq(completions))
	conversation_id = authenticated_client.post(
		"/api/conversations", json={"title": "Branch-local memory"},
	).json()["conversation"]["id"]
	authenticated_client.post(f"/api/conversations/{conversation_id}/stream", data={"prompt": "Общий контекст"})
	authenticated_client.post(
		f"/api/conversations/{conversation_id}/stream", data={"prompt": branch_local_message},
	)
	messages = authenticated_client.get(f"/api/conversations/{conversation_id}").json()["conversation"]["messages"]
	branch_message = next(message for message in messages if message["content"] == branch_local_message)
	authenticated_client.post(
		f"/api/conversations/{conversation_id}/stream",
		data={"prompt": "Какой LocalCache используется?", "edit_message_id": branch_message["id"]},
	)

	assert completions.extraction_calls == []
	assert not any(
		message["role"] == "system" and message["content"].startswith(chat_context.STRUCTURED_MEMORY_CONTEXT_PREFIX)
		for message in completions.stream_calls[-1]["messages"]
	)
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as db:
		assert read_user_memory(db, user_id) == EMPTY_PATCH


def test_memory_extraction_failure_does_not_break_successful_chat(authenticated_client, monkeypatch, caplog):

	message = "Сохрани устойчивое решение"
	completions = MemoryExtractionCompletions(failing_messages={message})
	monkeypatch.setattr(chat_providers, "client", FakeGroq(completions))
	conversation_id = authenticated_client.post(
		"/api/conversations", json={"title": "Memory failure"},
	).json()["conversation"]["id"]
	with caplog.at_level("WARNING", logger="velorian"):
		response = authenticated_client.post(
			f"/api/conversations/{conversation_id}/stream", data={"prompt": message},
		)

	assert response.status_code == 200
	authenticated_client.portal.call(memory_task_manager.drain)
	assert '"type": "done"' in response.text
	conversation = authenticated_client.get(f"/api/conversations/{conversation_id}").json()["conversation"]
	assert conversation["messages"][-1]["role"] == "assistant"
	assert conversation["messages"][-1]["status"] == "done"
	assert any("Memory extraction failed" in record.getMessage() for record in caplog.records)
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as db:
		assert read_user_memory(db, user_id) == EMPTY_PATCH
