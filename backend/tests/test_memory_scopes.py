import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.chat.memory import resolve_memory_source, upsert_preference_memory
from app.chat.memory_tasks import MemoryJob
from app.core.database import SessionLocal
from app.core.models import Conversation, Project, StructuredMemoryItem, MemoryExtractionRun
from app.generation import generation_worker as worker
from test_memory_provenance import make_source


def seed_source(user_id, project_id=None, *, offset=0):
	with SessionLocal() as db:
		chat = Conversation(user_id=user_id, project_id=project_id, title='Synthetic')
		db.add(chat)
		db.flush()
		source = make_source(db, user_id, datetime.now(timezone.utc) + timedelta(seconds=offset), chat.id)
		db.commit()
		return source, chat.id


def test_scoped_jobs_do_not_overwrite_other_scopes(authenticated_client, monkeypatch):
	user = authenticated_client.get('/api/auth/me').json()['user']['id']
	with SessionLocal() as db:
		projects = [Project(user_id=user, name='Synthetic') for _ in range(2)]
		db.add_all(projects)
		db.commit()
		project_ids = [p.id for p in projects]
		db.add(StructuredMemoryItem(user_id=user, scope='global', category='preferences', name='language', value='global'))
		db.commit()
	async def patch(*args, **kwargs):
		return {'project': {'database': 'SQLite'}, 'preferences': {'language': 'Python'}, 'decisions': ['Use SQLite']}
	monkeypatch.setattr(worker, '_extract_memory_patch', patch)
	for project_id in [None, *project_ids]:
		for _ in range(2):
			source, chat = seed_source(user, project_id)
			asyncio.run(worker._process_memory_job(MemoryJob(source.generation_run_id, user, chat, 'synthetic', 'Запомни решение')))
	with SessionLocal() as fresh:
		rows = list(fresh.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user)))
		assert len(rows) == 10
		for project_id in [None, *project_ids]:
			items = [row for row in rows if row.project_id == project_id and row.scope != 'global']
			assert len(items) == 3
			assert {item.scope for item in items} == ({'unassigned'} if project_id is None else {'project'})
		assert next(row.value for row in rows if row.scope == 'global') == 'global'


def test_source_scope_is_server_confirmed(authenticated_client):
	user = authenticated_client.get('/api/auth/me').json()['user']['id']
	with SessionLocal() as db:
		project = Project(user_id=user, name='Synthetic')
		db.add(project)
		db.commit()
		project_id = project.id
	source, chat = seed_source(user, project_id)
	assert source.scope == 'project' and source.project_id == project_id
	with SessionLocal() as db:
		assert resolve_memory_source(db, user, source.generation_run_id).conversation_id == chat
		with pytest.raises(ValueError):
			resolve_memory_source(db, 'wrong-user', source.generation_run_id)


@pytest.mark.parametrize('change', ['archive', 'trash', 'project', 'run-state'])
def test_source_changed_during_extraction_never_writes(authenticated_client, monkeypatch, change):
	from app.core.models import GenerationRun, GenerationRunStatus, utc_now
	user = authenticated_client.get('/api/auth/me').json()['user']['id']
	with SessionLocal() as db:
		project = Project(user_id=user, name='Synthetic')
		db.add(project)
		db.commit()
		project_id = project.id
	source, chat = seed_source(user, project_id)
	async def patch(*args, **kwargs):
		# Synthetic out-of-protocol mutation simulates source invalidation while
		# the provider is outstanding. Normal API admission is tested separately.
		with SessionLocal() as db:
			if change == 'archive':
				db.get(Project, project_id).archived_at = utc_now()
			elif change == 'trash':
				db.get(Conversation, chat).deleted_at = utc_now()
			elif change == 'project':
				db.get(Conversation, chat).project_id = None
			else:
				db.get(GenerationRun, source.generation_run_id).status = GenerationRunStatus.FAILED
			db.commit()
		return {'project': {'database': 'SQLite'}, 'preferences': {}, 'decisions': ['Use SQLite']}
	monkeypatch.setattr(worker, '_extract_memory_patch', patch)
	asyncio.run(worker._process_memory_job(MemoryJob(source.generation_run_id, user, chat, 'request', 'Запомни решение', source)))
	with SessionLocal() as db:
		assert not list(db.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user)))
		assert db.get(MemoryExtractionRun, source.generation_run_id).status == 'failed'


def test_invalid_or_forged_source_never_calls_provider(authenticated_client, monkeypatch):
	user = authenticated_client.get('/api/auth/me').json()['user']['id']
	with SessionLocal() as db:
		project = Project(user_id=user, name='Synthetic')
		db.add(project)
		db.commit()
		project_id = project.id
	source, chat = seed_source(user, project_id)
	calls = []
	async def forbidden(*args, **kwargs):
		calls.append(True)
		return None
	monkeypatch.setattr(worker, '_extract_memory_patch', forbidden)
	for job in (MemoryJob(source.generation_run_id, 'wrong-user', chat, 'request', 'Запомни решение', source),
		MemoryJob(source.generation_run_id, user, 'wrong-chat', 'request', 'Запомни решение', source),
		MemoryJob(source.generation_run_id, user, chat, 'request', 'Запомни решение', replace(source, scope='unassigned', project_id=None))):
		asyncio.run(worker._process_memory_job(job))
	with SessionLocal() as db:
		assert db.get(MemoryExtractionRun, source.generation_run_id) is None
	assert calls == []


def test_project_patch_rollback_includes_receipt(authenticated_client, monkeypatch):
	user = authenticated_client.get('/api/auth/me').json()['user']['id']
	with SessionLocal() as db:
		project = Project(user_id=user, name='Synthetic')
		db.add(project)
		db.commit()
		project_id = project.id
	source, chat = seed_source(user, project_id)
	with SessionLocal() as db:
		upsert_preference_memory(db, user, 'language', 'Legacy')
	async def patch(*args, **kwargs):
		return {'project': {'database': 'SQLite'}, 'preferences': {'language': 'Python'}, 'decisions': ['Use SQLite']}
	monkeypatch.setattr(worker, '_extract_memory_patch', patch)
	def fail(*args, **kwargs):
		raise RuntimeError('Synthetic persistence error')
	monkeypatch.setattr(worker, 'add_memory_decision', fail)
	asyncio.run(worker._process_memory_job(MemoryJob(source.generation_run_id, user, chat, 'request', 'Запомни решение', source)))
	with SessionLocal() as db:
		rows = list(db.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user)))
		assert [(row.scope, row.value) for row in rows] == [('unassigned', 'Legacy')]
		assert db.get(MemoryExtractionRun, source.generation_run_id).status == 'failed'


def test_archived_project_is_rejected_before_provider(authenticated_client, monkeypatch):
	from app.core.models import utc_now
	user = authenticated_client.get('/api/auth/me').json()['user']['id']
	with SessionLocal() as db:
		project = Project(user_id=user, name='Synthetic')
		db.add(project)
		db.commit()
		project_id = project.id
	source, chat = seed_source(user, project_id)
	with SessionLocal() as db:
		db.get(Project, project_id).archived_at = utc_now()
		db.commit()
	calls = []
	async def patch(*args, **kwargs):
		calls.append(True)
		return {'project': {}, 'preferences': {}, 'decisions': []}
	monkeypatch.setattr(worker, '_extract_memory_patch', patch)
	asyncio.run(worker._process_memory_job(MemoryJob(source.generation_run_id, user, chat, 'request', 'Запомни решение', source)))
	assert calls == []
	with SessionLocal() as db:
		assert db.get(MemoryExtractionRun, source.generation_run_id) is None


def test_scoped_freshness_and_reconfirmation(authenticated_client):
	user = authenticated_client.get('/api/auth/me').json()['user']['id']
	with SessionLocal() as db:
		project = Project(user_id=user, name='Synthetic')
		db.add(project)
		db.commit()
		project_id = project.id
	old, _ = seed_source(user, project_id)
	new, _ = seed_source(user, project_id, offset=1)
	with SessionLocal() as db:
		upsert_preference_memory(db, user, 'language', 'Python', source=old)
		upsert_preference_memory(db, user, 'language', 'Python', source=new)
		upsert_preference_memory(db, user, 'LANGUAGE', 'stale', source=old)
		upsert_preference_memory(db, user, 'language', 'Legacy unassigned')
	with SessionLocal() as db:
		rows = list(db.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user)))
		project_fact = next(row for row in rows if row.scope == 'project')
		assert project_fact.value == 'Python' and project_fact.source_message_id == new.message_id
		assert next(row.value for row in rows if row.scope == 'unassigned') == 'Legacy unassigned'


def test_memory_source_failure_does_not_change_done(authenticated_client, monkeypatch):
	import json
	from app.core.models import GenerationRun, GenerationRunStatus, Message
	from test_independent_generations import _seed_generation, _spec
	ids = _seed_generation(authenticated_client)
	async def stream(*args, **kwargs):
		yield 'Answer'
	def fail(*args, **kwargs):
		raise RuntimeError('Synthetic source lookup failure')
	monkeypatch.setattr(worker, '_stream_ai_deltas', stream)
	monkeypatch.setattr(worker, 'resolve_memory_source', fail)
	events = []
	spec = replace(_spec(ids), user_message_content='Запомни решение')
	asyncio.run(worker._execute_chat_generation(spec, lambda event: events.append(json.loads(event)), lambda: GenerationRunStatus.INTERRUPTED))
	assert [event['type'] for event in events].count('done') == 1
	assert not any(event['type'] == 'error' for event in events)
	with SessionLocal() as db:
		assert db.get(GenerationRun, spec.run_id).status == GenerationRunStatus.COMPLETED
		assert db.get(Message, spec.assistant_message_id).content == 'Answer'


def test_project_job_archive_admission_and_replay(authenticated_client, monkeypatch):
	from app.chat.memory_tasks import MemoryTaskManager
	from app.projects import locking, service
	from app.core.errors import AppError
	user = authenticated_client.get('/api/auth/me').json()['user']['id']
	with SessionLocal() as db:
		project = Project(user_id=user, name='Synthetic')
		db.add(project)
		db.commit()
		project_id = project.id
	source, chat = seed_source(user, project_id)
	job = MemoryJob(source.generation_run_id, user, chat, 'request', 'Запомни решение', source)
	async def scenario():
		entered, release = asyncio.Event(), asyncio.Event()
		calls = []
		async def patch(*args, **kwargs):
			calls.append(True)
			entered.set()
			await release.wait()
			return {'project': {'database': 'SQLite'}, 'preferences': {}, 'decisions': []}
		monkeypatch.setattr(worker, '_extract_memory_patch', patch)
		manager = MemoryTaskManager()
		monkeypatch.setattr(service, 'memory_task_manager', manager)
		manager.submit(job, worker._process_memory_job)
		try:
			await asyncio.wait_for(entered.wait(), 2)
			# Acquiring the gate while AI is blocked proves it is not held over I/O.
			async with locking.serialize_projects(user, project_id):
				with SessionLocal() as db, pytest.raises(AppError) as error:
					service.set_project_archived(db, project_id, user, archived=True)
				assert error.value.code == 'PROJECT_BUSY'
		finally:
			release.set()
			await manager.drain()
		await worker._process_memory_job(job)
		assert calls == [True]
	asyncio.run(scenario())
	with SessionLocal() as db:
		service.set_project_archived(db, project_id, user, archived=True)
	# Archive wins before a late enqueue: no new extraction or fact writes.
	new_source = replace(source, generation_run_id='missing')
	asyncio.run(worker._process_memory_job(replace(job, source=new_source)))
	with SessionLocal() as db:
		assert db.get(MemoryExtractionRun, source.generation_run_id).status == 'completed'
