import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.models import Conversation, GenerationRun, GenerationRunStatus, Message, Project, StructuredMemoryItem, utc_now
from test_projects_api import _register, _create


def test_delete_empty_project_and_access_controls(client):
	assert client.delete('/api/projects/missing').status_code == 401
	_register(client)
	project = _create(client)
	url = f"/api/projects/{project['id']}"
	client.headers['X-CSRF-Token'] = 'wrong'
	assert client.delete(url).status_code == 403
	client.headers['X-CSRF-Token'] = client.get('/api/auth/csrf').json()['csrfToken']
	response = client.delete(url)
	assert response.status_code == 204 and not response.content
	assert client.get(url).status_code == 404
	foreign = _create(client)
	_register(client)
	client.headers['X-Request-ID'] = 'same-error'
	assert client.delete(f"/api/projects/{foreign['id']}").json() == client.delete('/api/projects/missing').json()


@pytest.mark.parametrize('dependency', ['conversation', 'trash', 'memory'])
def test_delete_preserves_dependencies(client, dependency):
	user_id = _register(client)
	project = _create(client)
	with SessionLocal() as db:
		if dependency == 'memory':
			item = StructuredMemoryItem(user_id=user_id, project_id=project['id'], scope='project', category='project', name='repository', value='Synthetic')
		else:
			item = Conversation(user_id=user_id, project_id=project['id'], title='Synthetic', deleted_at=utc_now() if dependency == 'trash' else None)
		db.add(item)
		db.commit()
		item_id = item.id
	response = client.delete(f"/api/projects/{project['id']}")
	assert response.status_code == 409 and response.json()['error']['code'] == 'PROJECT_NOT_EMPTY'
	with SessionLocal() as db:
		assert db.get(type(item), item_id) is not None
		assert db.get(Project, project['id']) is not None


@pytest.mark.parametrize('busy', ['run', 'pending', 'active', 'durable-memory'])
def test_archive_rejects_busy_project(client, monkeypatch, busy):
	user_id = _register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id']}).json()['conversation']
	if busy in {'run', 'durable-memory'}:
		from app.core.models import MemoryExtractionRun
		with SessionLocal() as db:
			message = Message(conversation_id=chat['id'], role='user', content='Synthetic')
			db.add(message)
			db.flush()
			run = GenerationRun(user_id=user_id, conversation_id=chat['id'], branch_anchor_message_id=message.id,
				idempotency_key=chat['id'], status=GenerationRunStatus.RUNNING if busy == 'run' else GenerationRunStatus.COMPLETED)
			db.add(run)
			db.flush()
			if busy == 'durable-memory':
				db.add(MemoryExtractionRun(generation_run_id=run.id, user_id=user_id, status='processing'))
			db.commit()
	else:
		from app.chat.memory_tasks import memory_task_manager, MemoryJob
		job = MemoryJob('synthetic', user_id, chat['id'], 'request', 'Synthetic')
		monkeypatch.setattr(memory_task_manager, '_pending', [(job, None)] if busy == 'pending' else [])
		monkeypatch.setattr(memory_task_manager, '_active', {'synthetic': (job, None)} if busy == 'active' else {})
	response = client.post(f"/api/projects/{project['id']}/archive")
	assert response.status_code == 409 and response.json()['error']['code'] == 'PROJECT_BUSY'
	with SessionLocal() as db:
		assert db.get(Project, project['id']).archived_at is None


@pytest.mark.parametrize('operation', ['create', 'assign'])
@pytest.mark.parametrize('lifecycle', ['archive', 'delete'])
@pytest.mark.parametrize('lifecycle_first', [True, False])
def test_project_mutations_serialize(client, monkeypatch, operation, lifecycle, lifecycle_first):
	user_id = _register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={}).json()['conversation']
	from app.main import app
	from app.projects import locking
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
			cookies=dict(client.cookies), headers=dict(client.headers)) as http:
			async def change():
				if operation == 'create':
					return await http.post('/api/conversations', json={'projectId': project['id']})
				return await http.patch(f"/api/conversations/{chat['id']}/project", json={'projectId': project['id']})
			async def transition():
				url = f"/api/projects/{project['id']}"
				return await http.delete(url) if lifecycle == 'delete' else await http.post(url + '/archive')
			async with original(user_id, project['id']):
				first = asyncio.create_task(transition() if lifecycle_first else change())
				await asyncio.wait_for(arrived.get(), 2)
				second = asyncio.create_task(change() if lifecycle_first else transition())
				await asyncio.wait_for(arrived.get(), 2)
			return await asyncio.gather(first, second)
	first, second = asyncio.run(scenario())
	assert first.status_code == (204 if lifecycle_first and lifecycle == 'delete' else 200)
	assert second.status_code == ((404 if lifecycle == 'delete' else 409) if lifecycle_first else (409 if lifecycle == 'delete' else 200))


@pytest.mark.parametrize('actions', [('archive', 'restore'), ('restore', 'archive'),
	('archive', 'delete'), ('delete', 'archive'), ('restore', 'delete'), ('delete', 'restore')])
def test_lifecycle_operations_share_project_gate(client, actions):
	_register(client)
	project = _create(client)
	url = f"/api/projects/{project['id']}"
	from app.main import app
	async def scenario():
		async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
			cookies=dict(client.cookies), headers=dict(client.headers)) as http:
			async def send(action):
				return await http.delete(url) if action == 'delete' else await http.post(url + '/' + action)
			return await asyncio.gather(*(send(action) for action in actions))
	responses = asyncio.run(scenario())
	assert all(response.status_code in {200, 204, 404} for response in responses)
	assert sum(response.status_code == 204 for response in responses) == (1 if 'delete' in actions else 0)
	if 'delete' in actions:
		assert client.get(url).status_code == 404
