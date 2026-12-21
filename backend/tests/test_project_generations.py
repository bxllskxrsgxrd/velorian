import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import select

from app.chat import chat_context
from app.core.database import SessionLocal
from app.core.models import Conversation, GenerationRun, KnowledgeItem, Message, Project, StructuredMemoryItem
from app.providers import chat_providers
from test_projects_api import _register, _create
from test_api import FakeGroq, RecordingCompletions


def test_project_context_never_resolves_general_knowledge(client, monkeypatch):
	user = _register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id'], 'title': 'Synthetic'}).json()['conversation']
	with SessionLocal() as db:
		message = Message(conversation_id=chat['id'], role='user', content='Найди в базе знаний knowledge_id=anything подход новости')
		db.add(message)
		db.commit()
		def forbidden(*args, **kwargs):
			raise AssertionError('General KB must not be resolved')
		monkeypatch.setattr(chat_context, 'resolve_knowledge_query', forbidden)
		context, result, used, _ = chat_context.build_chat_context(db, chat['id'], user, message.content, message, knowledge_search=True)
		assert result is None and not used
		assert all('<knowledge_context>' not in item['content'] for item in context)


def test_project_http_scopes_files_retry_edit_and_reconnect(client, monkeypatch):
	user = _register(client)
	projects = [_create(client) for _ in range(2)]
	chats = [client.post('/api/conversations', json={'projectId': project['id'], 'title': 'Synthetic'}).json()['conversation'] for project in projects]
	with SessionLocal() as db:
		db.add(KnowledgeItem(user_id=user, source_type='manual', title='database', content='UNCONNECTED_KB_DOCUMENT'))
		for scope, project_id, value in [('global', None, 'global database'), ('unassigned', None, 'unassigned database'),
			('project', projects[0]['id'], 'alpha database'), ('project', projects[1]['id'], 'beta database')]:
			db.add(StructuredMemoryItem(user_id=user, scope=scope, project_id=project_id, category='project', name='database', value=value))
		db.commit()
	completions = RecordingCompletions()
	monkeypatch.setattr(chat_providers, 'client', FakeGroq(completions))
	for i, chat in enumerate(chats):
		url = f"/api/conversations/{chat['id']}/stream"
		response = client.post(url, data={'prompt': 'database document', 'search_mode': 'knowledge', 'knowledge_id': 'anything'},
			files={'files': ('facts.txt', f'database document {i}'.encode(), 'text/plain')})
		assert response.status_code == 200 and '"type": "done"' in response.text
		context = str(completions.calls[-1]['messages'])
		assert ('alpha database' if i == 0 else 'beta database') in context
		assert ('beta database' if i == 0 else 'alpha database') not in context
		assert 'unassigned database' not in context and 'global database' in context
		assert f'database document {i}' in context
		assert '<knowledge_context>' not in context
		assert 'UNCONNECTED_KB_DOCUMENT' not in context
		events = [json.loads(line) for line in response.text.splitlines()]
		meta = events[0]
		reconnect = client.get(f"/api/generation-runs/{meta['generationRunId']}/stream", params={'conversation_id': chat['id'], 'assistant_message_id': meta['assistantMessageId']})
		assert reconnect.status_code == 200 and 'completed' in reconnect.text
		for action in ('retry_message_id', 'edit_message_id'):
			reply = client.post(url, data={action: meta['userMessage']['id'], 'prompt': 'database document'})
			assert reply.status_code == 200 and '"type": "done"' in reply.text
			assert '<knowledge_context>' not in str(completions.calls[-1]['messages'])
			assert 'unassigned database' not in str(completions.calls[-1]['messages'])
	assert len(completions.calls) == 6


def test_archived_project_cannot_generate(client):
	_register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id']}).json()['conversation']
	client.post(f"/api/projects/{project['id']}/archive")
	response = client.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'Hello'})
	assert response.status_code == 409 and response.json()['error']['code'] == 'PROJECT_ARCHIVED'


@pytest.mark.parametrize('archive_first', [True, False])
def test_archive_and_generation_admission_order(client, monkeypatch, archive_first):
	user = _register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id'], 'title': 'Synthetic'}).json()['conversation']
	from app.main import app
	from app.projects import locking
	from app.generation import generation_routes
	monkeypatch.setattr(chat_providers, 'client', FakeGroq())
	original = locking.serialize_projects
	start = generation_routes._start_chat
	async def scenario():
		arrived = asyncio.Queue()
		release = asyncio.Event()
		@asynccontextmanager
		async def observed(*args):
			await arrived.put(None)
			async with original(*args):
				yield
		async def blocked_start(*args, **kwargs):
			assert not args[-1].in_transaction()
			await release.wait()
			return await start(*args, **kwargs)
		monkeypatch.setattr(locking, 'serialize_projects', observed)
		monkeypatch.setattr(generation_routes, '_start_chat', blocked_start)
		async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver', cookies=dict(client.cookies), headers=dict(client.headers)) as http:
			async def archive():
				return await http.post(f"/api/projects/{project['id']}/archive")
			async def generate():
				return await http.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'Hello'})
			async with original(user, project['id']):
				first = asyncio.create_task(archive() if archive_first else generate())
				await asyncio.wait_for(arrived.get(), 2)
				second = asyncio.create_task(generate() if archive_first else archive())
				await asyncio.wait_for(arrived.get(), 2)
			try:
				archived = await asyncio.wait_for(first if archive_first else second, 2)
			finally:
				release.set()
			generated = await (second if archive_first else first)
			return archived, generated
	archived, generated = asyncio.run(scenario())
	assert archived.status_code == (200 if archive_first else 409)
	assert generated.status_code == (409 if archive_first else 200)
	if not archive_first:
		assert archived.json()['error']['code'] == 'PROJECT_BUSY'


def test_completed_run_is_busy_until_memory_handoff(client, monkeypatch):
	_register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id'], 'title': 'Synthetic'}).json()['conversation']
	from app.main import app
	from app.generation import generation_worker as worker
	from app.chat.memory_tasks import memory_task_manager
	from app.core.models import MemoryExtractionRun, GenerationRunStatus
	complete = worker._complete_generation
	monkeypatch.setattr(chat_providers, 'client', FakeGroq())
	async def scenario():
		completed, release, memory_entered, memory_release = (asyncio.Event() for _ in range(4))
		async def paused(*args, **kwargs):
			result = await complete(*args, **kwargs)
			completed.set()
			await release.wait()
			return result
		async def memory_patch(*args, **kwargs):
			memory_entered.set()
			await memory_release.wait()
			return {'project': {'database': 'SQLite'}, 'preferences': {}, 'decisions': []}
		monkeypatch.setattr(worker, '_complete_generation', paused)
		monkeypatch.setattr(worker, '_extract_memory_patch', memory_patch)
		async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver', cookies=dict(client.cookies), headers=dict(client.headers)) as http:
			request = asyncio.create_task(http.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'Запомни database SQLite'}))
			try:
				await asyncio.wait_for(completed.wait(), 2)
				assert (await http.post(f"/api/projects/{project['id']}/archive")).json()['error']['code'] == 'PROJECT_BUSY'
				release.set()
				response = await request
				assert '"type": "done"' in response.text
				await asyncio.wait_for(memory_entered.wait(), 2)
				assert (await http.post(f"/api/projects/{project['id']}/archive")).json()['error']['code'] == 'PROJECT_BUSY'
			finally:
				release.set()
				memory_release.set()
				await request
				await memory_task_manager.drain()
			assert (await http.post(f"/api/projects/{project['id']}/archive")).status_code == 200
	asyncio.run(scenario())
	with SessionLocal() as db:
		assert db.scalar(select(StructuredMemoryItem).where(StructuredMemoryItem.project_id == project['id'])).value == 'SQLite'


def test_project_preparation_releases_transactions_before_ai(client, monkeypatch):
	from dataclasses import replace
	from app.main import app
	from app.core.database import get_db
	from app.chat import branch_summaries, chat_attachments
	from app.generation import generation_routes
	from test_api import _set_chat_settings
	_register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id']}).json()['conversation']
	sessions, stages = [], []
	def tracked_session():
		with SessionLocal() as db:
			sessions.append(db)
			yield db
	app.dependency_overrides[get_db] = tracked_session
	def check(stage):
		assert all(not db.in_transaction() for db in sessions)
		stages.append(stage)
	async def title(*args, **kwargs):
		check('title')
		return 'Synthetic title'
	original = chat_attachments._extract_file
	async def extract(*args, **kwargs):
		check('file')
		return await original(*args, **kwargs)
	async def summary(*args, **kwargs):
		check('summary')
		return 'Earlier database discussion'
	monkeypatch.setattr(generation_routes, '_generate_chat_title', title)
	monkeypatch.setattr(chat_attachments, '_extract_file', extract)
	monkeypatch.setattr(branch_summaries, '_generate_branch_summary', summary)
	monkeypatch.setattr(chat_providers, 'client', FakeGroq())
	_set_chat_settings(monkeypatch, replace(chat_context.settings, history_token_budget=1))
	try:
		for i in range(3):
			response = client.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'database document'},
				files={'files': ('facts.txt', b'database document', 'text/plain')} if i == 0 else None)
			assert response.status_code == 200 and '"type": "done"' in response.text
	finally:
		app.dependency_overrides.pop(get_db, None)
	assert set(stages) == {'title', 'file', 'summary'}


def test_project_compact_retry_keeps_kb_isolated(client, monkeypatch):
	from test_api import ContextRejectingCompletions
	user = _register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id'], 'title': 'Synthetic'}).json()['conversation']
	with SessionLocal() as db:
		db.add(StructuredMemoryItem(user_id=user, project_id=project['id'], scope='project', category='project', name='database', value='SQLite'))
		db.commit()
	provider = ContextRejectingCompletions()
	monkeypatch.setattr(chat_providers, 'client', FakeGroq(provider))
	response = client.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'database document', 'search_mode': 'knowledge'})
	assert response.status_code == 200 and '"type": "done"' in response.text
	assert len(provider.calls) == 2
	assert all('<knowledge_context>' not in str(call['messages']) for call in provider.calls)
	assert [message['role'] for message in provider.calls[-1]['messages']] == ['system', 'user']


def test_project_stop_live_reconnect_preserves_partial(client, monkeypatch):
	_register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id'], 'title': 'Synthetic'}).json()['conversation']
	from app.main import app
	from app.generation import generation_worker as worker
	from app.generation.generation_tasks import generation_task_manager
	from app.core.models import GenerationRunStatus, MemoryExtractionRun
	async def scenario():
		entered, release, subscribed = (asyncio.Event() for _ in range(3))
		calls = []
		async def stream(messages, *args, **kwargs):
			calls.append(messages)
			yield 'Partial answer'
			entered.set()
			await release.wait()
		original = generation_task_manager.subscribe_with_snapshot
		def subscribe(run_id):
			result = original(run_id)
			subscribed.set()
			return result
		monkeypatch.setattr(worker, '_stream_ai_deltas', stream)
		monkeypatch.setattr(generation_task_manager, 'subscribe_with_snapshot', subscribe)
		async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver', cookies=dict(client.cookies), headers=dict(client.headers)) as http:
			request = asyncio.create_task(http.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'Hello'}))
			try:
				await asyncio.wait_for(entered.wait(), 2)
				with SessionLocal() as db:
					run = db.scalar(select(GenerationRun).where(GenerationRun.conversation_id == chat['id']))
				reconnect = asyncio.create_task(http.get(f'/api/generation-runs/{run.id}/stream', params={'conversation_id': chat['id'], 'assistant_message_id': run.assistant_message_id}))
				await asyncio.wait_for(subscribed.wait(), 2)
				assert (await http.post(f'/api/messages/{run.assistant_message_id}/stop-generation')).status_code == 200
				first, restored = await asyncio.gather(request, reconnect)
				assert first.status_code == restored.status_code == 200
				assert 'Partial answer' in restored.text and 'snapshot' in restored.text
				assert len(calls) == 1
			finally:
				release.set()
				await request
			with SessionLocal() as db:
				assert db.get(GenerationRun, run.id).status == GenerationRunStatus.STOPPED
				assert db.get(Message, run.assistant_message_id).content == 'Partial answer'
				assert db.get(MemoryExtractionRun, run.id) is None
	asyncio.run(scenario())


@pytest.mark.parametrize('cancelled', [False, True])
def test_failed_preparation_cleans_admission_and_transaction(client, monkeypatch, cancelled):
	user = _register(client)
	project = _create(client)
	chat = client.post('/api/conversations', json={'projectId': project['id'], 'title': 'Synthetic'}).json()['conversation']
	from app.main import app
	from app.generation import generation_routes
	from app.generation.generation_tasks import generation_task_manager
	from app.core.errors import AppError
	async def scenario():
		entered, release = asyncio.Event(), asyncio.Event()
		async def fail(*args, **kwargs):
			db = args[-1]
			db.add(Message(conversation_id=chat['id'], role='user', content='Uncommitted'))
			db.flush()
			entered.set()
			if cancelled:
				await release.wait()
			raise AppError(503, 'AI_SERVICE_ERROR', 'Synthetic failure')
		monkeypatch.setattr(generation_routes, '_start_chat', fail)
		async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver', cookies=dict(client.cookies), headers=dict(client.headers)) as http:
			request = asyncio.create_task(http.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'Hello'}))
			await asyncio.wait_for(entered.wait(), 2)
			if cancelled:
				request.cancel()
				with pytest.raises(asyncio.CancelledError):
					await request
			else:
				assert (await request).status_code == 503
			assert not generation_task_manager.is_preparing_conversation(user, chat['id'])
			assert (await http.post(f"/api/projects/{project['id']}/archive")).status_code == 200
	asyncio.run(scenario())
	with SessionLocal() as db:
		assert db.scalar(select(Message).where(Message.conversation_id == chat['id'])) is None


def test_p9_provider_context_plain_and_two_projects_keep_global_preferences(client, monkeypatch):
	"""Check actual provider messages, including the ordinary-chat control."""
	user = _register(client)
	projects = [_create(client) for _ in range(2)]
	chats = [client.post('/api/conversations', json={'title': 'Synthetic', **({'projectId': project['id']} if project else {})}).json()['conversation'] for project in [None, *projects]]
	with SessionLocal() as db:
		for scope, project_id, value in [('global', None, 'global_database'), ('unassigned', None, 'plain_database'),
			('project', projects[0]['id'], 'alpha_database'), ('project', projects[1]['id'], 'beta_database')]:
			db.add(StructuredMemoryItem(user_id=user, scope=scope, project_id=project_id, category='project', name='database', value=value))
		for scope, project_id, value in [('global', None, 'глобальный стиль'), ('project', projects[0]['id'], 'стиль проекта A')]:
			db.add(StructuredMemoryItem(user_id=user, scope=scope, project_id=project_id, category='preferences', name='response_style', value=value))
		db.commit()
	completions = RecordingCompletions()
	monkeypatch.setattr(chat_providers, 'client', FakeGroq(completions))
	for index, chat in enumerate(chats):
		response = client.post(f"/api/conversations/{chat['id']}/stream", data={'prompt': 'database response style'})
		assert response.status_code == 200 and '"type": "done"' in response.text
		context = str(completions.calls[-1]['messages'])
		assert 'global_database' in context
		for i, token in enumerate(('plain_database', 'alpha_database', 'beta_database')):
			assert (token in context) == (i == index)
		assert ('стиль проекта A' in context) == (index == 1)
		assert ('глобальный стиль' in context) == (index != 1)
	with SessionLocal() as db:
		assert db.scalar(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user,
			StructuredMemoryItem.scope == 'global', StructuredMemoryItem.name == 'response_style')).value == 'глобальный стиль'
