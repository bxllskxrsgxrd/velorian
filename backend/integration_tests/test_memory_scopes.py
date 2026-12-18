"""Real PostgreSQL scoped writes; providers are replaced, S3 is not used."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from test_project_postgres import pg_engine
from test_project_lifecycle import isolated_services
from app.chat.memory import resolve_memory_source, upsert_preference_memory
from app.chat.memory_tasks import MemoryJob
from app.core.database import Base
from app.core.migrations import run_migrations
from app.core.models import Conversation, GenerationRun, GenerationRunStatus, MemoryExtractionRun, Message, Project, StructuredMemoryItem, User
from app.generation import generation_worker as worker


def seed(pg_engine):
	Base.metadata.create_all(pg_engine)
	with pg_engine.begin() as connection:
		run_migrations(connection)
	sessions = sessionmaker(pg_engine, expire_on_commit=False)
	with sessions() as db:
		user = User(login='synthetic', email='synthetic@example.test', password_hash='test')
		db.add(user)
		db.flush()
		projects = [Project(user_id=user.id, name='Synthetic') for _ in range(2)]
		db.add_all(projects)
		db.flush()
		sources = []
		for i, project in enumerate([projects[0], projects[0], projects[1]]):
			chat = Conversation(user_id=user.id, project_id=project.id, title='Synthetic')
			db.add(chat)
			db.flush()
			message = Message(conversation_id=chat.id, role='user', content='Synthetic', created_at=datetime.now(timezone.utc) + timedelta(seconds=i))
			db.add(message)
			db.flush()
			run = GenerationRun(user_id=user.id, conversation_id=chat.id, branch_anchor_message_id=message.id, status=GenerationRunStatus.COMPLETED, idempotency_key=str(uuid4()))
			db.add(run)
			db.flush()
			sources.append(resolve_memory_source(db, user.id, run.id))
		db.commit()
	return sessions, user.id, sources


def test_pg_concurrent_scoped_upserts_keep_newest_source(pg_engine):
	sessions, user, sources = seed(pg_engine)
	barrier = threading.Barrier(3)
	def save(source, value):
		with sessions() as db:
			barrier.wait(timeout=5)
			upsert_preference_memory(db, user, 'language', value, source=source)
	with ThreadPoolExecutor(max_workers=3) as pool:
		futures = [pool.submit(save, source, value) for source, value in zip(sources, ['old', 'new', 'other-project'])]
		for future in futures:
			future.result(timeout=10)
	with sessions() as db:
		rows = list(db.scalars(select(StructuredMemoryItem)))
		assert {(row.project_id, row.value, row.source_message_id) for row in rows} == {
			(sources[1].project_id, 'new', sources[1].message_id),
			(sources[2].project_id, 'other-project', sources[2].message_id)}


def test_pg_parallel_jobs_are_scoped_atomic_and_deduplicated(pg_engine, monkeypatch):
	sessions, user, sources = seed(pg_engine)
	monkeypatch.setattr(worker, 'SessionLocal', sessions)
	calls = []
	async def patch(*args, **kwargs):
		calls.append(kwargs['conversation_id'])
		# Provider boundary: neither the claim transaction nor its row locks
		# may remain open across external I/O.
		with sessions() as db:
			chat = db.scalar(select(Conversation).where(Conversation.id == kwargs['conversation_id']).with_for_update(nowait=True))
			assert db.scalar(select(Project).where(Project.id == chat.project_id).with_for_update(nowait=True)) is not None
		return {'project': {'database': 'PostgreSQL'}, 'preferences': {'language': 'Python'}, 'decisions': ['Use PostgreSQL']}
	monkeypatch.setattr(worker, '_extract_memory_patch', patch)
	jobs = [MemoryJob(source.generation_run_id, user, source.conversation_id, 'synthetic', 'Запомни решение', source) for source in sources]
	async def scenario():
		await asyncio.gather(*(worker._process_memory_job(job) for job in [*jobs, jobs[0]]))
	asyncio.run(scenario())
	assert len(calls) == 3
	with sessions() as db:
		assert len(list(db.scalars(select(StructuredMemoryItem)))) == 6
		assert {row.scope for row in db.scalars(select(StructuredMemoryItem))} == {'project'}
		assert [row.status for row in db.scalars(select(MemoryExtractionRun))] == ['completed'] * 3
