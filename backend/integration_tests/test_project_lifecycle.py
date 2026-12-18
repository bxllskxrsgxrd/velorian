"""Project HTTP races on real PostgreSQL, without S3 or AI services."""
import asyncio
import shutil
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from test_project_postgres import pg_engine  # reuse isolated PostgreSQL schema/cleanup
from conftest import TEST_DIR
from app.auth.auth import COOKIE_NAME, create_session_token
from app.core.database import Base, get_db
from app.core.models import Conversation, Project, User
from app.main import app
from app.projects import locking, routes


@pytest.fixture(scope='session', autouse=True)
def isolated_services():
	# Overrides the suite-wide S3 fixture; pg_engine owns all resources here.
	yield
	from app.core.database import engine
	engine.dispose()
	shutil.rmtree(TEST_DIR, ignore_errors=True)


@pytest.mark.parametrize('operation', ['create', 'assign'])
@pytest.mark.parametrize('lifecycle', ['archive', 'delete'])
@pytest.mark.parametrize('lifecycle_first', [True, False])
def test_pg_project_races(pg_engine, monkeypatch, operation, lifecycle, lifecycle_first):
	Base.metadata.create_all(pg_engine)
	sessions = sessionmaker(pg_engine, expire_on_commit=False)
	with sessions() as db:
		user = User(login='synthetic', email='synthetic@example.test', password_hash='test-only')
		db.add(user)
		db.flush()
		project = Project(user_id=user.id, name='Synthetic')
		chat = Conversation(user_id=user.id, title='Synthetic')
		db.add_all([project, chat])
		db.commit()
		user_id, project_id, chat_id = user.id, project.id, chat.id
	def get_session():
		with sessions() as db:
			yield db
	app.dependency_overrides[get_db] = get_session
	# Activity persistence uses its own Session; keep it in the same isolated schema.
	from app.core import observability
	monkeypatch.setattr(observability, 'SessionLocal', sessions)
	original = locking.serialize_projects
	async def scenario():
		arrived = asyncio.Queue()
		@asynccontextmanager
		async def observed(*args):
			await arrived.put(None)
			async with original(*args):
				yield
		monkeypatch.setattr(locking, 'serialize_projects', observed)
		async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
			cookies={COOKIE_NAME: create_session_token(user_id)}) as http:
			http.headers['X-CSRF-Token'] = (await http.get('/api/auth/csrf')).json()['csrfToken']
			async def change():
				return (await http.post('/api/conversations', json={'projectId': project_id}) if operation == 'create'
					else await http.patch(f'/api/conversations/{chat_id}/project', json={'projectId': project_id}))
			async def transition():
				return (await http.delete(f'/api/projects/{project_id}') if lifecycle == 'delete'
					else await http.post(f'/api/projects/{project_id}/archive'))
			async with original(user_id, project_id):
				first = asyncio.create_task(transition() if lifecycle_first else change())
				await asyncio.wait_for(arrived.get(), 3)
				second = asyncio.create_task(change() if lifecycle_first else transition())
				await asyncio.wait_for(arrived.get(), 3)
			return await asyncio.gather(first, second)
	try:
		first, second = asyncio.run(scenario())
		assert first.status_code == (204 if lifecycle_first and lifecycle == 'delete' else 200)
		assert second.status_code == ((404 if lifecycle == 'delete' else 409) if lifecycle_first else (409 if lifecycle == 'delete' else 200))
		with sessions() as db:
			linked = list(db.scalars(select(Conversation).where(Conversation.project_id == project_id)))
			assert len(linked) == (0 if lifecycle_first else 1)
	finally:
		app.dependency_overrides.pop(get_db, None)


@pytest.mark.parametrize('operation', ['rename', 'archive', 'restore', 'assignment'])
def test_pg_noop_releases_row_lock_before_session_cleanup(pg_engine, operation):
	from app.projects.service import rename_project, set_project_archived
	from app.projects.conversations import assign_empty_conversation
	Base.metadata.create_all(pg_engine)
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
		if operation == 'rename':
			rename_project(db, project.id, user.id, 'Synthetic')
		elif operation == 'assignment':
			assign_empty_conversation(db, chat.id, user.id, project.id)
		else:
			set_project_archived(db, project.id, user.id, archived=operation == 'archive')
			set_project_archived(db, project.id, user.id, archived=operation == 'archive')
		# NOWAIT proves transaction completion without timing thresholds or sleeps.
		with sessions() as other:
			assert other.scalar(select(Project).where(Project.id == project.id).with_for_update(nowait=True)) is not None
			assert other.scalar(select(Conversation).where(Conversation.id == chat.id).with_for_update(nowait=True)) is not None
