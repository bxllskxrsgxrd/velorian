"""Project generation admission on real isolated PostgreSQL, without S3."""
import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from test_project_postgres import pg_engine
from test_project_lifecycle import isolated_services
from provider_stub import FakeGroq
from app.auth.auth import COOKIE_NAME, create_session_token
from app.core.database import Base, get_db
from app.core.migrations import run_migrations
from app.core.models import Conversation, GenerationRun, Project, StructuredMemoryItem, User
from app.main import app
from app.projects import locking
from app.generation import generation_routes, generation_worker, generation_runs, generation_tasks
from app.chat import memory
from app.core import observability
from app.providers import chat_providers


@pytest.fixture
def project_server(pg_engine, monkeypatch):
	Base.metadata.create_all(pg_engine)
	with pg_engine.begin() as connection:
		run_migrations(connection)
	sessions = sessionmaker(pg_engine, expire_on_commit=False)
	with sessions() as db:
		user = User(login='synthetic', email='synthetic@example.test', password_hash='test')
		db.add(user)
		db.flush()
		project = Project(user_id=user.id, name='Synthetic')
		db.add(project)
		db.flush()
		chat = Conversation(user_id=user.id, project_id=project.id, title='Synthetic')
		db.add(chat)
		db.commit()
		ids = user.id, project.id, chat.id
	def get_session():
		with sessions() as db:
			yield db
	app.dependency_overrides[get_db] = get_session
	for module in (generation_worker, generation_runs, generation_tasks, memory, observability):
		monkeypatch.setattr(module, 'SessionLocal', sessions)
	monkeypatch.setattr(chat_providers, 'client', FakeGroq())
	# ASGITransport does not run lifespan. Earlier TestClient fixtures close the
	# shared manager on shutdown; reproduce startup for this isolated server.
	generation_worker.memory_task_manager.start()
	try:
		yield sessions, ids
	finally:
		app.dependency_overrides.pop(get_db, None)


@pytest.mark.parametrize('archive_first', [True, False])
def test_pg_archive_generation_admission(project_server, monkeypatch, archive_first):
	sessions, (user, project, chat) = project_server
	original = locking.serialize_projects
	start = generation_routes._start_chat
	async def scenario():
		arrived, release = asyncio.Queue(), asyncio.Event()
		@asynccontextmanager
		async def observed(*args):
			await arrived.put(None)
			async with original(*args):
				yield
		async def paused(*args, **kwargs):
			assert not args[-1].in_transaction()
			await release.wait()
			return await start(*args, **kwargs)
		monkeypatch.setattr(locking, 'serialize_projects', observed)
		monkeypatch.setattr(generation_routes, '_start_chat', paused)
		async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver', cookies={COOKIE_NAME: create_session_token(user)}) as http:
			http.headers['X-CSRF-Token'] = (await http.get('/api/auth/csrf')).json()['csrfToken']
			async def archive():
				return await http.post(f'/api/projects/{project}/archive')
			async def generate():
				return await http.post(f'/api/conversations/{chat}/stream', data={'prompt': 'Hello'})
			async with original(user, project):
				first = asyncio.create_task(archive() if archive_first else generate())
				await asyncio.wait_for(arrived.get(), 3)
				second = asyncio.create_task(generate() if archive_first else archive())
				await asyncio.wait_for(arrived.get(), 3)
			try:
				archived = await asyncio.wait_for(first if archive_first else second, 3)
			finally:
				release.set()
			generated = await (second if archive_first else first)
			assert archived.status_code == (200 if archive_first else 409)
			assert generated.status_code == (409 if archive_first else 200)
	asyncio.run(scenario())
	with sessions() as db:
		assert len(list(db.scalars(select(GenerationRun)))) == (0 if archive_first else 1)


def test_pg_completion_handoff_and_no_provider_row_locks(project_server, monkeypatch):
	sessions, (user, project, chat) = project_server
	original = generation_worker._complete_generation
	async def scenario():
		completed, release, memory_started, memory_release = (asyncio.Event() for _ in range(4))
		async def stream(*args, **kwargs):
			with sessions() as db:
				assert db.scalar(select(Project).where(Project.id == project).with_for_update(nowait=True)) is not None
				assert db.scalar(select(Conversation).where(Conversation.id == chat).with_for_update(nowait=True)) is not None
			yield 'Synthetic answer'
		async def paused(*args, **kwargs):
			result = await original(*args, **kwargs)
			completed.set()
			await release.wait()
			return result
		async def extract(*args, **kwargs):
			memory_started.set()
			await memory_release.wait()
			return {'project': {'database': 'PostgreSQL'}, 'preferences': {}, 'decisions': []}
		monkeypatch.setattr(generation_worker, '_stream_ai_deltas', stream)
		monkeypatch.setattr(generation_worker, '_complete_generation', paused)
		monkeypatch.setattr(generation_worker, '_extract_memory_patch', extract)
		async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver', cookies={COOKIE_NAME: create_session_token(user)}) as http:
			http.headers['X-CSRF-Token'] = (await http.get('/api/auth/csrf')).json()['csrfToken']
			request = asyncio.create_task(http.post(f'/api/conversations/{chat}/stream', data={'prompt': 'Запомни database PostgreSQL'}))
			try:
				await asyncio.wait_for(completed.wait(), 3)
				assert (await http.post(f'/api/projects/{project}/archive')).json()['error']['code'] == 'PROJECT_BUSY'
				release.set()
				assert '"type": "done"' in (await request).text
				await asyncio.wait_for(memory_started.wait(), 3)
				assert (await http.post(f'/api/projects/{project}/archive')).json()['error']['code'] == 'PROJECT_BUSY'
			finally:
				release.set()
				memory_release.set()
				await request
				await generation_worker.memory_task_manager.drain()
			assert (await http.post(f'/api/projects/{project}/archive')).status_code == 200
	asyncio.run(scenario())
	with sessions() as db:
		assert db.scalar(select(StructuredMemoryItem).where(StructuredMemoryItem.project_id == project)).value == 'PostgreSQL'
