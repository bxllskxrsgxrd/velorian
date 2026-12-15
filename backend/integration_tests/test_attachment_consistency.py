from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, select

from app.chat import chat_attachments
from app.providers import chat_providers
from app.generation import generation_routes
from app.documents import storage as storage_module
from app.core.database import SessionLocal, get_db
from app.main import app
from app.core.models import Attachment, DocumentChunk, GenerationRun, KnowledgeItem, Message
from app.core.observability import drain_observability_writes
from app.documents.storage import S3FileStorage, build_storage_key
from provider_stub import FakeGroq


class InjectedFailure(RuntimeError):
	pass


class FaultStorage(S3FileStorage):
	def __init__(self):
		super().__init__()
		self.saves = 0
		self.fail_on = None
		self.fail_after_write = False

	async def save(self, key, content, content_type):
		self.saves += 1
		if self.saves == self.fail_on and not self.fail_after_write:
			raise InjectedFailure("storage save failed")
		await super().save(key, content, content_type)
		if self.saves == self.fail_on:
			raise InjectedFailure("storage wrote the file then failed")


@pytest.mark.parametrize(("mode", "failure"), [
	(mode, failure)
	for mode in ("upload", "paste", "retry", "edit")
	for failure in ("second_save", "before_commit", "run_creation")
] + [("upload", "after_write")])
def test_startup_failure_keeps_storage_and_database_consistent(
	authenticated_client, monkeypatch, mode, failure,
):
	storage = FaultStorage()
	monkeypatch.setattr(storage_module, "_storage", storage)
	monkeypatch.setattr(chat_providers, "client", FakeGroq())
	for module in (chat_attachments, generation_routes):
		monkeypatch.setattr(module, "settings", replace(module.settings, user_message_inline_char_limit=32))
	conversation_id = authenticated_client.post(
		"/api/conversations", json={"title": "Attachment consistency"},
	).json()["conversation"]["id"]
	url = f"/api/conversations/{conversation_id}/stream"
	source = authenticated_client.post(
		url, data={"prompt": "Source input"}, files=[
			("files", ("source-one.txt", b"Existing first file", "text/plain")),
			("files", ("source-two.txt", b"Existing second file", "text/plain")),
		],
	)
	assert source.status_code == 200 and '"type": "done"' in source.text
	with SessionLocal() as db:
		source_user = db.scalar(select(Message).where(Message.conversation_id == conversation_id, Message.role == "user"))
		source_id = source_user.id
		source_attachment = db.scalar(select(Attachment).where(Attachment.message_id == source_id))
		source_attachment_id, source_key = source_attachment.id, source_attachment.storage_key
	knowledge = authenticated_client.post(
		f"/api/knowledge/attachments/{source_attachment_id}", json={"filters": {}},
	)
	assert knowledge.status_code == 200
	knowledge_id = knowledge.json()["item"]["id"]
	with SessionLocal() as db:
		# Protect a legacy shared object as well as the separate knowledge copy.
		shared = KnowledgeItem(
			user_id=db.get(KnowledgeItem, knowledge_id).user_id,
			source_type="file", title="Shared original", content="Existing first file",
			storage_key=source_key, current_storage_key=source_key,
			mime_type="text/plain", original_filename="source-one.txt",
		)
		db.add(shared)
		db.commit()
		shared_id = shared.id
	authenticated_client.portal.call(drain_observability_writes)

	def disk_keys():
		return {item["Key"] for page in storage.client.get_paginator("list_objects_v2").paginate(Bucket=storage.bucket) for item in page.get("Contents", [])}

	def records():
		with SessionLocal() as db:
			return {
				model.__tablename__: set(db.scalars(select(model.id).where(model.conversation_id == conversation_id)))
				for model in (Message, Attachment, DocumentChunk, GenerationRun)
			}

	baseline_files, baseline_records = disk_keys(), records()
	data = {"prompt": "Attempt"}
	files = [
		("files", ("attempt-one.txt", b"New first file", "text/plain")),
		("files", ("attempt-two.txt", b"New second file", "text/plain")),
	]
	if mode == "paste":
		data["prompt"] = "Pasted input " * 10
		files = files[:1]
	elif mode in {"retry", "edit"}:
		data[f"{mode}_message_id"] = source_id
		files = []
	request_id = f"failure-{uuid4().hex}"
	hits = []

	def fail_commit(_db):
		hits.append("before_commit")
		raise InjectedFailure("database commit failed")

	def failing_db():
		with SessionLocal() as db:
			event.listen(db, "before_commit", fail_commit)
			yield db

	def fail_run_creation(**kwargs):
		hits.append("run_creation")
		raise InjectedFailure("run creation failed")

	async def post_attempt():
		async with httpx.AsyncClient(
			transport=httpx.ASGITransport(app, raise_app_exceptions=False), base_url="http://testserver",
			cookies=dict(authenticated_client.cookies),
			headers={**dict(authenticated_client.headers), "X-Request-ID": request_id},
		) as client:
			return await client.post(url, data=data, files=files or None)

	with monkeypatch.context() as fault:
		if failure in {"second_save", "after_write"}:
			fault.setattr(storage, "fail_on", storage.saves + (2 if failure == "second_save" else 1))
			fault.setattr(storage, "fail_after_write", failure == "after_write")
		elif failure == "before_commit":
			fault.setitem(app.dependency_overrides, get_db, failing_db)
		else:
			fault.setattr(generation_routes, "get_or_create_generation_run", fail_run_creation)
		response = authenticated_client.portal.call(post_attempt)
	assert response.status_code == 500
	if failure in {"before_commit", "run_creation"}:
		assert hits == [failure]
	assert disk_keys() == baseline_files
	assert records() == baseline_records
	for item_id in (knowledge_id, shared_id):
		download = authenticated_client.get(f"/api/knowledge/{item_id}/file?original=true")
		assert download.status_code == 200 and download.content == b"Existing first file"

	# Retrying the failed delivery must create a complete, usable generation.
	retried = authenticated_client.portal.call(post_attempt)
	assert retried.status_code == 200 and '"type": "done"' in retried.text
	authenticated_client.portal.call(drain_observability_writes)
	with SessionLocal() as db:
		attachments = list(db.scalars(select(Attachment).where(Attachment.conversation_id == conversation_id)))
		items = list(db.scalars(select(KnowledgeItem).where(KnowledgeItem.id.in_([knowledge_id, shared_id]))))
		referenced = {item.storage_key for item in attachments}
		referenced.update(item.storage_key for item in items if item.storage_key)
		referenced.update(item.current_storage_key for item in items if item.current_storage_key)
		assert disk_keys() == baseline_files | referenced
		messages = list(db.scalars(select(Message).where(Message.conversation_id == conversation_id)))
		runs = list(db.scalars(select(GenerationRun).where(GenerationRun.conversation_id == conversation_id)))
		assert len(messages) == 4 and len(runs) == 2 and len(attachments) == 4
		assert all(message.status == "done" for message in messages)


@pytest.mark.parametrize("reference", ["attachment", "knowledge_original", "knowledge_current"])
def test_compensation_preserves_a_file_if_commit_succeeded_before_error(
	authenticated_client, reference,
):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	conversation_id = authenticated_client.post(
		"/api/conversations", json={"title": "Uncertain commit outcome"},
	).json()["conversation"]["id"]
	storage = S3FileStorage()
	key = build_storage_key(user_id, "conversations", conversation_id)

	async def scenario():
		with SessionLocal() as db:
			with pytest.raises(InjectedFailure):
				async with chat_attachments.pending_message_attachments(db) as pending:
					pending.append((storage, key))
					await storage.save(key, b"Committed content", "text/plain")
					if reference == "attachment":
						message = Message(conversation_id=conversation_id, role="user", content="Saved", status="done")
						db.add(message)
						db.flush()
						db.add(Attachment(
							conversation_id=conversation_id, message_id=message.id,
							name="saved.txt", content_type="text/plain", size=17,
							storage_path="", storage_key=key,
						))
					else:
						item = KnowledgeItem(user_id=user_id, source_type="file", title="Saved")
						if reference == "knowledge_original":
							item.storage_key = key
						else:
							item.current_storage_key = key
						db.add(item)
					db.commit()
					raise InjectedFailure("commit acknowledgement failed")
			assert await storage.get(key) == b"Committed content"
			if reference == "attachment":
				assert db.scalar(select(Attachment.id).where(Attachment.storage_key == key)) is not None
			else:
				column = KnowledgeItem.storage_key if reference == "knowledge_original" else KnowledgeItem.current_storage_key
				assert db.scalar(select(KnowledgeItem.id).where(column == key)) is not None

	authenticated_client.portal.call(scenario)
