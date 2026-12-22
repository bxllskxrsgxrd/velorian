"""Committed user actions, not HTTP traffic or AI internals."""
import asyncio
import json
from collections import Counter
from uuid import uuid4
import pytest

from sqlalchemy import select
from app.core.database import SessionLocal
from app.core.models import ActivityEvent, Conversation, Message
from app.core.observability import drain_observability_writes


def rows(uid):
    asyncio.run(drain_observability_writes())
    with SessionLocal() as db:
        return list(db.scalars(select(ActivityEvent).where(ActivityEvent.user_id==uid).order_by(ActivityEvent.created_at)))


def test_conversation_project_changes_have_confirmed_actor_and_scope(authenticated_client):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    pid=c.post('/api/projects',json={'name':'PRIVATE_PROJECT'}).json()['project']['id']
    cid=c.post('/api/conversations',json={'title':'PRIVATE_TITLE','projectId':pid}).json()['conversation']['id']
    assert c.patch(f'/api/conversations/{cid}',json={'title':'PRIVATE_RENAMED'}).status_code==200
    assert c.patch(f'/api/conversations/{cid}',json={'title':'PRIVATE_RENAMED'}).status_code==200
    assert c.patch(f'/api/conversations/{cid}/project',json={'projectId':None}).status_code==200
    assert c.patch(f'/api/conversations/{cid}/project',json={'projectId':None}).status_code==200
    assert c.delete(f'/api/conversations/{cid}').status_code==204
    assert c.delete(f'/api/conversations/{cid}').status_code==404
    assert c.post(f'/api/conversations/trash/{cid}/restore').status_code==200
    events=rows(uid);counts=Counter(r.event_type for r in events)
    for kind in ['conversation.created','conversation.renamed','conversation.project_changed','conversation.deleted','conversation.restored']:
        assert counts[kind]==1
    for row in events:
        event=json.loads(row.diagnostic_envelope)
        assert event['actor_user_id']==uid and event['subject_user_id']==uid
        assert event['request_id'] and event['correlation_id'] and event['instance_id']
        assert event['event_id']==row.id and event['created_at'].endswith('+00:00')
        assert 'PRIVATE_' not in row.diagnostic_envelope
        if row.resource_type=='project':assert event['project_id']==pid
        if row.event_type=='conversation.created':assert (event['conversation_id'],event['project_id'])==(cid,pid)
        if row.event_type=='conversation.project_changed':assert event['conversation_id']==cid and event['project_id'] is None
    assert c.delete(f'/api/conversations/{cid}').status_code==204
    assert c.delete(f'/api/conversations/trash/{cid}').status_code==204
    assert sum(r.event_type=='conversation.purged' for r in rows(uid))==1


def test_rating_actions_do_not_log_comments_or_idempotent_updates(authenticated_client):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    with SessionLocal() as db:
        message=Message(conversation_id=cid,role='assistant',content='PRIVATE_RESPONSE',status='done')
        db.add(message);db.commit();mid=message.id
    url=f'/api/messages/{mid}/rating';payload={'score':5,'comment':'PRIVATE_COMMENT'}
    assert c.put(url,json=payload).status_code==200
    assert c.put(url,json=payload).status_code==200
    assert c.delete(url).status_code==204 and c.delete(url).status_code==204
    events=[r for r in rows(uid) if r.event_type.startswith('message.')]
    assert Counter(r.event_type for r in events)=={'message.rated':1,'message.rating_deleted':1}
    for row in events:
        assert row.resource_id==mid and json.loads(row.diagnostic_envelope)['conversation_id']==cid
        assert 'PRIVATE_' not in row.diagnostic_envelope


def test_knowledge_edits_files_and_approaches_are_logged_without_content(authenticated_client):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    aid=c.post('/api/approaches',json={'name':'Private-'+uuid4().hex}).json()['item']['id']
    assert c.patch(f'/api/approaches/{aid}',json={'description':'PRIVATE_APPROACH'}).status_code==200
    assert c.delete(f'/api/approaches/{aid}').status_code==204
    kid=c.post('/api/knowledge',json={'title':'PRIVATE_TITLE','content':'PRIVATE_KB'}).json()['item']['id']
    assert c.patch(f'/api/knowledge/{kid}',json={'content':'PRIVATE_UPDATED'}).status_code==200
    assert c.delete(f'/api/knowledge/{kid}').status_code==204
    assert c.delete(f'/api/knowledge/trash/{kid}').status_code==204
    uploaded=c.post('/api/knowledge/files',files={'file':('PRIVATE_FILE.txt',b'PRIVATE_DOCUMENT','text/plain')})
    assert uploaded.status_code==200;fid=uploaded.json()['item']['id']
    assert c.put(f'/api/knowledge/{fid}/file',data={'title':'PRIVATE_TITLE'},files={'file':('PRIVATE_REPLACED.txt',b'PRIVATE_DOCUMENT2','text/plain')}).status_code==200
    events=rows(uid);counts=Counter(r.event_type for r in events)
    for kind in ['approach.created','approach.updated','approach.deleted','knowledge.created','knowledge.updated','knowledge.purged','knowledge.file_uploaded','knowledge.file_replaced']:
        assert counts[kind]==1
    assert all('PRIVATE_' not in r.diagnostic_envelope for r in events)


def test_failed_mutation_does_not_log_success_and_reads_do_not_log_activity(authenticated_client,monkeypatch):
    from sqlalchemy.orm import Session
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Before'}).json()['conversation']['id']
    before=[r.id for r in rows(uid)]
    for _ in range(2):
        assert c.get('/api/profile/activity').status_code==200
        assert c.get(f'/api/conversations/{cid}').status_code==200
    assert [r.id for r in rows(uid)]==before
    original=Session.commit
    def fail(db):
        if any(isinstance(obj,Conversation) for obj in db.dirty):raise RuntimeError('synthetic rollback')
        original(db)
    monkeypatch.setattr(Session,'commit',fail)
    import pytest
    with pytest.raises(RuntimeError):c.patch(f'/api/conversations/{cid}',json={'title':'After'})
    assert [r.id for r in rows(uid)]==before
    with SessionLocal() as db:assert db.get(Conversation,cid).title=='Before'


def test_purge_deletes_activity_and_rejects_late_replay(authenticated_client):
    from app.core.activity_telemetry import activity_snapshot,persist_activity_batch
    from app.operations.user_data import purge_user
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    delayed=activity_snapshot(user_id=uid,event_type='conversation.created',resource_type='conversation',resource_id=cid)
    assert rows(uid)
    purge_user(uid,writers_stopped=True,execute=True)
    assert not rows(uid)
    assert persist_activity_batch([delayed],SessionLocal)==0
    with SessionLocal() as db:
        assert not any(uid in (r.diagnostic_envelope or '') for r in db.scalars(select(ActivityEvent)))


def test_saving_attachment_and_rated_message_is_idempotent_activity(authenticated_client):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    pid=c.post('/api/projects',json={'name':'Synthetic'}).json()['project']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic','projectId':pid}).json()['conversation']['id']
    with SessionLocal() as db:
        message=Message(conversation_id=cid,role='assistant',content='PRIVATE_RESPONSE',status='done');db.add(message);db.commit();mid=message.id
    result=c.post(f'/api/messages/{mid}/markdown-file',json={'name':'PRIVATE_FILE'})
    assert result.status_code==200;aid=result.json()['attachment']['id']
    saved=c.post(f'/api/knowledge/attachments/{aid}',json={});assert saved.status_code==200
    kid=saved.json()['item']['id']
    assert c.post(f'/api/knowledge/attachments/{aid}',json={}).status_code==200
    assert c.put(f'/api/messages/{mid}/rating',json={'score':5}).status_code==200
    for _ in range(2):assert c.post(f'/api/knowledge/messages/{mid}').status_code==200
    events=rows(uid);counts=Counter(r.event_type for r in events)
    assert counts['knowledge.created']==1 and counts['knowledge.saved_from_message']==1 and counts['file.generated']==1
    for row in events:
        if row.event_type in {'file.generated','knowledge.created','knowledge.saved_from_message','message.rated'}:
            event=json.loads(row.diagnostic_envelope)
            assert (event['conversation_id'],event['project_id'])==(cid,pid)
            assert 'PRIVATE_' not in row.diagnostic_envelope
    assert c.delete(f'/api/knowledge/{kid}').status_code==204
    for _ in range(2):assert c.post(f'/api/knowledge/attachments/{aid}',json={}).status_code==200
    assert sum(r.event_type=='knowledge.restored' for r in rows(uid))==1


def test_rejected_rated_knowledge_bundle_does_not_log_success(authenticated_client):
    from sqlalchemy.exc import IntegrityError
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    with SessionLocal() as db:
        message=Message(conversation_id=cid,role='assistant',content='Synthetic response',status='done');db.add(message);db.commit();mid=message.id
    assert c.put(f'/api/messages/{mid}/rating',json={'score':5}).status_code==200
    assert len(c.post(f'/api/knowledge/messages/{mid}').json()['items'])==1
    assert c.post(f'/api/messages/{mid}/markdown-file',json={}).status_code==200
    before=[r.id for r in rows(uid)]
    # Existing business constraint rejects the second source_message_id; LOG.2.3 must not
    # change that behavior or claim a successful save after its rollback.
    with pytest.raises(IntegrityError):c.post(f'/api/knowledge/messages/{mid}')
    assert [r.id for r in rows(uid)]==before


@pytest.mark.parametrize('prefix',['/api/approaches','/api/knowledge/approaches'])
def test_approach_lifecycle_includes_archive_without_logging_noops(authenticated_client,prefix):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id'];name='Private-'+uuid4().hex
    response=c.post(prefix,json={'name':name});assert response.status_code in {200,201};aid=response.json()['item']['id']
    for _ in range(2):assert c.patch(f'{prefix}/{aid}',json={'name':name+'Changed'}).status_code==200
    kid=c.post('/api/knowledge',json={'title':'Synthetic','content':'Synthetic','approach_id':aid}).json()['item']['id']
    for _ in range(2):assert c.delete(f'{prefix}/{aid}').status_code==204
    assert c.delete(f'/api/knowledge/{kid}').status_code==204
    assert c.delete(f'/api/knowledge/trash/{kid}').status_code==204
    assert c.delete(f'{prefix}/{aid}').status_code==204
    events=[r for r in rows(uid) if r.resource_id==aid]
    assert Counter(r.event_type for r in events)=={'approach.created':1,'approach.updated':1,'approach.archived':1,'approach.deleted':1}
    assert all(r.resource_type=='approach' and 'Private-' not in r.diagnostic_envelope for r in events)
