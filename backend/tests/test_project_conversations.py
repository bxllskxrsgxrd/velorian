import asyncio
from contextlib import asynccontextmanager

import pytest
import httpx
from sqlalchemy import event, select

from app.core.database import SessionLocal, engine
from app.core.models import Conversation, Message, BranchSummary, GenerationRun, GenerationRunStatus, Attachment, DocumentChunk
from test_projects_api import _register, _create
from test_api import FakeGroq


def test_create_filter_and_reassign_empty_conversations(client):
	_register(client)
	one, two = _create(client), _create(client)
	plain = client.post('/api/conversations', json={'title': 'Plain'}).json()['conversation']
	assert plain['projectId'] is None
	project = client.post('/api/conversations', json={'title': 'Scoped', 'projectId': one['id']}).json()['conversation']
	assert project['projectId'] == one['id']
	assert [c['id'] for c in client.get('/api/conversations', params={'projectId': one['id']}).json()['conversations']] == [project['id']]
	assert [c['id'] for c in client.get('/api/conversations', params={'unassigned': True}).json()['conversations']] == [plain['id']]
	assert len(client.get('/api/conversations').json()['conversations']) == 2
	url = f"/api/conversations/{plain['id']}/project"
	for target in (one['id'], two['id'], None):
		changed = client.patch(url, json={'projectId': target})
		assert changed.status_code == 200 and changed.json()['conversation']['projectId'] == target
		assert client.patch(url, json={'projectId': target}).json() == changed.json()
	assert client.get(f"/api/conversations/{project['id']}").json()['conversation']['projectId'] == one['id']
	assert client.get('/api/conversations', params={'projectId': one['id'], 'unassigned': True}).status_code == 422
	assert client.patch(url, json={}).status_code == 422
	assert client.patch(url, json={'projectId': None, 'user_id': 'other'}).status_code == 422


def test_filtered_list_uses_constant_queries_without_related_data(client):
	user_id = _register(client)
	project = _create(client)
	with SessionLocal() as db:
		db.add_all(Conversation(user_id=user_id, project_id=project['id'], title=f'Chat {i}') for i in range(10))
		db.commit()
	statements = []
	def collect(_conn, _cursor, statement, _params, _context, _many):
		if statement.lstrip().upper().startswith('SELECT'):
			statements.append(statement)
	event.listen(engine, 'before_cursor_execute', collect)
	try:
		response = client.get('/api/conversations', params={'projectId': project['id']})
	finally:
		event.remove(engine, 'before_cursor_execute', collect)
	assert len(response.json()['conversations']) == 10
	assert len(statements) == 3  # session user, owned project, filtered conversations
	assert not any('FROM messages' in statement or 'FROM structured_memory_items' in statement for statement in statements)


def test_archived_project_generation_is_blocked_before_provider_or_persistence(client, monkeypatch):
	_register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id']}).json()['conversation']
	assert client.post(f"/api/projects/{project['id']}/archive").status_code == 200
	from app.generation import generation_routes
	def forbidden(*args, **kwargs):
		raise AssertionError('Provider must not be resolved')
	monkeypatch.setattr(generation_routes, '_chat_providers', forbidden)
	response = client.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'Remember this'})
	assert response.status_code == 409
	assert response.json()['error']['code'] == 'PROJECT_ARCHIVED'
	with SessionLocal() as db:
		assert not db.scalar(select(Message).where(Message.conversation_id == chat['id']))
		assert not db.scalar(select(GenerationRun).where(GenerationRun.conversation_id == chat['id']))


@pytest.mark.parametrize('content', ['message', 'summary', 'run', 'attachment', 'chunk'])
def test_nonempty_conversation_cannot_be_assigned(client, content):
	user_id = _register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={}).json()['conversation']
	with SessionLocal() as db:
		# Independent FK anchors keep these checks meaningful even when the
		# conversation itself has no messages (legacy/inconsistent child scope).
		anchor = Conversation(user_id=user_id, title='Anchor')
		db.add(anchor)
		db.flush()
		message = Message(conversation_id=chat['id'] if content == 'message' else anchor.id, role='user', content='Inactive branch', is_active=False)
		db.add(message)
		db.flush()
		if content == 'summary':
			db.add(BranchSummary(conversation_id=chat['id'], branch_anchor_message_id=message.id, summarized_through_message_id=message.id, summary_text='Protected facts'))
		if content == 'run':
			db.add(GenerationRun(user_id=user_id, conversation_id=chat['id'], branch_anchor_message_id=message.id, idempotency_key=chat['id'], status=GenerationRunStatus.COMPLETED))
		if content in {'attachment', 'chunk'}:
			attachment = Attachment(conversation_id=chat['id'], message_id=message.id, name='test', content_type='text/plain', size=1, storage_path='synthetic')
			db.add(attachment)
			db.flush()
			if content == 'chunk':
				db.add(DocumentChunk(conversation_id=chat['id'], attachment_id=attachment.id, position=0, content='Synthetic'))
		db.commit()
	assert client.patch(f"/api/conversations/{chat['id']}/project", json={'projectId': project['id']}).status_code == 409


@pytest.mark.parametrize('active', [False, True])
def test_memory_jobs_prevent_assignment_even_without_messages(client, monkeypatch, active):
	user_id = _register(client)
	chat = client.post('/api/conversations', json={}).json()['conversation']
	project = _create(client)
	from app.chat.memory_tasks import memory_task_manager, MemoryJob
	job = MemoryJob('synthetic-run', user_id, chat['id'], 'synthetic-request', 'Synthetic')
	monkeypatch.setattr(memory_task_manager, '_active', {'synthetic-run': (job, None)} if active else {})
	monkeypatch.setattr(memory_task_manager, '_pending', [] if active else [(job, None)])
	assert client.patch(f"/api/conversations/{chat['id']}/project", json={'projectId': project['id']}).status_code == 409


def test_ownership_archives_trash_and_csrf(client):
	_register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id']}).json()['conversation']
	url = f"/api/conversations/{chat['id']}/project"
	client.headers['X-CSRF-Token'] = 'wrong'
	assert client.patch(url, json={'projectId': None}).status_code == 403
	client.headers['X-CSRF-Token'] = client.get('/api/auth/csrf').json()['csrfToken']
	client.post(f"/api/projects/{project['id']}/archive")
	assert client.patch(url, json={'projectId': None}).status_code == 409
	assert client.post('/api/conversations', json={'projectId': project['id']}).status_code == 409
	client.post(f"/api/projects/{project['id']}/restore")
	client.delete(f"/api/conversations/{chat['id']}")
	assert client.patch(url, json={'projectId': None}).status_code == 409
	_register(client)
	assert client.patch(url, json={'projectId': None}).status_code == 404
	assert client.post('/api/conversations', json={'projectId': project['id']}).status_code == 404
	assert client.get('/api/conversations', params={'projectId': project['id']}).status_code == 404


@pytest.mark.parametrize('first', ['message', 'assignment'])
def test_assignment_serializes_with_first_message(client, monkeypatch, first):
	user_id = _register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={}).json()['conversation']
	from app.main import app
	from app.generation.generation_tasks import generation_task_manager
	from app.providers import chat_providers
	monkeypatch.setattr(chat_providers, 'client', FakeGroq())
	original = generation_task_manager.serialize_conversation

	async def scenario():
		arrived = asyncio.Queue()
		@asynccontextmanager
		async def observed(user, conversation):
			await arrived.put(None)
			async with original(user, conversation):
				yield
		monkeypatch.setattr(generation_task_manager, 'serialize_conversation', observed)
		async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
			cookies=dict(client.cookies), headers=dict(client.headers)) as http:
			async def send(kind):
				if kind == 'assignment':
					return await http.patch(f"/api/conversations/{chat['id']}/project", json={'projectId': project['id']})
				return await http.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'Hello'})
			async with original(user_id, chat['id']):
				one = asyncio.create_task(send(first))
				await asyncio.wait_for(arrived.get(), 2)
				two = asyncio.create_task(send('assignment' if first == 'message' else 'message'))
				await asyncio.wait_for(arrived.get(), 2)
			return await asyncio.gather(one, two)
	one, two = asyncio.run(scenario())
	assert one.status_code == 200 and two.status_code == (409 if first == 'message' else 200)
	with SessionLocal() as db:
		row = db.get(Conversation, chat['id'])
		assert row.project_id == (project['id'] if first == 'assignment' else None)
		assert len(list(db.scalars(select(GenerationRun).where(GenerationRun.conversation_id == chat['id'])))) == 1


def test_large_history_returns_all_scoped_and_unassigned_metadata(client):
	"""P.9: old conversations remain reachable beyond common page limits."""
	from datetime import datetime, timedelta, timezone
	user_id = _register(client)
	project = _create(client)
	other_project = _create(client)
	with SessionLocal() as db:
		rows = [Conversation(user_id=user_id, project_id=project['id'], title=f'History {i}',
			updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc) + timedelta(days=i)) for i in range(250)]
		plain = Conversation(user_id=user_id, title='Plain history')
		other = Conversation(user_id=user_id, project_id=other_project['id'], title='Other project')
		db.add_all([*rows, plain, other])
		db.commit()
		expected = [row.id for row in reversed(rows)]
		plain_id, other_id = plain.id, other.id
	scoped = client.get('/api/conversations', params={'projectId': project['id']}).json()['conversations']
	assert [row['id'] for row in scoped] == expected
	assert all('messages' not in row for row in scoped)
	assert {row['id'] for row in client.get('/api/conversations').json()['conversations']} == {*expected, plain_id, other_id}
	assert [row['id'] for row in client.get('/api/conversations', params={'unassigned': True}).json()['conversations']] == [plain_id]
	assert client.get(f'/api/conversations/{expected[-1]}').status_code == 200
