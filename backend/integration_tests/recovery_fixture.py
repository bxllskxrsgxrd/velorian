"""Synthetic source and restored application verifier, run in fresh processes."""
import asyncio
import json
import sys
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
from sqlalchemy import select
from fastapi.testclient import TestClient
from app.main import app
from app.core.database import SessionLocal, engine
from app.core.models import (User, Message, GenerationRun, MemoryExtractionRun,
    StructuredMemoryItem, Attachment, KnowledgeItem, AIBudgetDay, AIBudgetReservation)
from app.documents.storage import get_file_storage, build_storage_key
from app.core.migrations import MIGRATIONS, SCHEMA_MIGRATIONS
from app.providers.ai_budget import BudgetLedger
from app.providers import paid_calls
from app.core.errors import AppError


def login(client, name):
    csrf = client.get('/api/auth/csrf').json()['csrfToken']
    client.headers['X-CSRF-Token'] = csrf
    result = client.post('/api/auth/login', json={'identifier': name, 'password': 'synthetic-password'})
    assert result.status_code == 200
    client.headers['X-CSRF-Token'] = result.json()['csrfToken']
    return result.json()['user']


def budget_snapshot():
    with SessionLocal() as db:
        return dict(days=[list(row) for row in db.execute(select(AIBudgetDay.day, AIBudgetDay.subject,
            AIBudgetDay.spent_units, AIBudgetDay.reserved_units, AIBudgetDay.blocked_unknown).order_by(AIBudgetDay.day, AIBudgetDay.subject))],
            reservations=[list(row) for row in db.execute(select(AIBudgetReservation.key,
                AIBudgetReservation.state, AIBudgetReservation.reserved_units, AIBudgetReservation.actual_units).order_by(AIBudgetReservation.key))])


def seed():
    data = {}
    with TestClient(app) as client:
        for name in ('alice', 'bob'):
            csrf = client.get('/api/auth/csrf').json()['csrfToken']; client.headers['X-CSRF-Token'] = csrf
            result = client.post('/api/auth/register', json={'login': name, 'email': name+'@example.invalid', 'password': 'synthetic-password'})
            assert result.status_code == 200
            client.headers['X-CSRF-Token'] = result.json()['csrfToken']
            user_id = result.json()['user']['id']
            project = client.post('/api/projects', json={'name': name+' project'}).json()['project']['id']
            conversation = client.post('/api/conversations', json={'projectId': project, 'title': name+' conversation'}).json()['conversation']['id']
            item = client.post('/api/knowledge/files', files={'file': ('notes.txt', (name+' knowledge').encode(), 'text/plain')}).json()['item']['id']
            data[name] = dict(user=user_id, project=project, conversation=conversation, knowledge=item)
            with SessionLocal() as db:
                db.add(StructuredMemoryItem(user_id=user_id, scope='global', category='preferences', name='language', value=name+' language'))
                db.add(StructuredMemoryItem(user_id=user_id, scope='project', project_id=project, category='project', name='goal', value=name+' project fact'))
                db.commit()
        alice = data['alice']
        with SessionLocal() as db:
            db.get(User, alice['user']).role = 'owner'
            original = db.get(KnowledgeItem, alice['knowledge'])
            db.add(KnowledgeItem(user_id=alice['user'], source_type='file', title='Shared object', storage_key=original.storage_key))
            for status in ('running', 'completed'):
                prompt = Message(conversation_id=alice['conversation'], role='user', content='Synthetic prompt', status='done')
                db.add(prompt); db.flush()
                answer = Message(conversation_id=alice['conversation'], role='assistant', content='Synthetic answer', status='streaming' if status == 'running' else 'done', reply_to_id=prompt.id)
                db.add(answer); db.flush()
                run = GenerationRun(user_id=alice['user'], conversation_id=alice['conversation'], branch_anchor_message_id=prompt.id,
                    assistant_message_id=answer.id, idempotency_key=str(uuid4()), status=status)
                db.add(run); db.flush()
                alice[status] = run.id
                if status == 'completed':
                    db.add(MemoryExtractionRun(generation_run_id=run.id, user_id=alice['user'], status='processing'))
                else:
                    key = build_storage_key(alice['user'], 'conversations', alice['conversation'])
                    client.portal.call(get_file_storage().save, key, b'alice attachment', 'text/plain')
                    attachment = Attachment(conversation_id=alice['conversation'], message_id=prompt.id,
                        name='attachment.txt', content_type='text/plain', size=16, storage_path='', storage_key=key)
                    db.add(attachment); db.flush(); alice['attachment'] = attachment.id
            db.commit()
        ledger = BudgetLedger(engine, user_limit=Decimal('10'), app_limit=Decimal('20'))
        for key in ('reserved', 'dispatching', 'unknown', 'settled'):
            ledger.reserve(key=key, user_id=alice['user'], provider='mock', model='mock', amount=Decimal('0.01'))
            if key != 'reserved': ledger.mark_dispatched(key)
            if key == 'unknown': ledger.finalize(key, None)
            if key == 'settled': ledger.finalize(key, Decimal('0.005'))
        data['orphan'] = 'users/'+alice['user']+'/orphan'
        client.portal.call(get_file_storage().save, data['orphan'], b'orphan retained by backup', 'text/plain')
        data['budget'] = budget_snapshot()
    return data


def verify(data):
    with TestClient(app) as client:
        for name, other_name in [('alice', 'bob'), ('bob', 'alice')]:
            own, other = data[name], data[other_name]
            user = login(client, name)
            assert user['role'] == ('owner' if name == 'alice' else 'user')
            assert client.get('/api/projects/'+own['project']).status_code == 200
            assert client.get('/api/conversations/'+own['conversation']).status_code == 200
            assert client.get('/api/knowledge/'+own['knowledge']+'/file').content == (name+' knowledge').encode()
            for path in ('/api/projects/'+other['project'], '/api/conversations/'+other['conversation'], '/api/knowledge/'+other['knowledge']+'/file'):
                assert client.get(path).status_code == 404
            with SessionLocal() as db:
                values = list(db.scalars(select(StructuredMemoryItem.value).where(StructuredMemoryItem.user_id == own['user'])))
                assert set(values) == {name+' language', name+' project fact'}
        login(client, 'alice')
        assert client.get('/api/attachments/'+data['alice']['attachment']).content == b'alice attachment'
        with SessionLocal() as db:
            assert db.get(GenerationRun, data['alice']['running']).status.value == 'interrupted'
            assert db.get(GenerationRun, data['alice']['completed']).status.value == 'completed'
            assert db.get(MemoryExtractionRun, data['alice']['completed']).status == 'interrupted'
            assert sorted(db.scalars(select(SCHEMA_MIGRATIONS.c.version))) == sorted(version for version, _ in MIGRATIONS)
        assert budget_snapshot() == data['budget']
        async def forbidden(**kwargs): raise AssertionError('Paid AI resumed after restore')
        try:
            client.portal.call(lambda: paid_calls.completion(forbidden, {'model': 'mock'}, user_id=data['alice']['user'],
                correlation_id='restored', purpose='memory', event_id=str(uuid4())))
        except AppError as error:
            assert error.code == 'AI_RECOVERY_HOLD'
        else: raise AssertionError('Missing restore hold')
    return dict(verified=True, isolation=True, budgets_preserved=True, unfinished_interrupted=True)


if __name__ == '__main__':
    result = seed() if sys.argv[1] == 'seed' else verify(json.loads(Path(sys.argv[2]).read_text()))
    if sys.argv[1] == 'seed': Path(sys.argv[2]).write_text(json.dumps(result), encoding='utf-8')
    else: print(json.dumps(result))
    engine.dispose()
