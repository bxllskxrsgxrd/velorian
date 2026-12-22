"""User intents use committed messages/runs; reconnect is not another intent."""
import json
from collections import Counter
from sqlalchemy import select
from app.core.database import SessionLocal
from app.core.models import ActivityEvent, Conversation, User
from app.providers import chat_providers
from test_api import FakeGroq
from test_user_activity import rows
from test_independent_generations import _seed_generation


def test_send_edit_retry_and_reconnect_do_not_duplicate_user_actions(authenticated_client,monkeypatch):
    monkeypatch.setattr(chat_providers,'client',FakeGroq())
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    pid=c.post('/api/projects',json={'name':'Synthetic'}).json()['project']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic','projectId':pid}).json()['conversation']['id']
    url=f'/api/conversations/{cid}/stream'
    def send(data,key):
        response=c.post(url,data=data,headers={'X-Request-ID':key})
        assert response.status_code==200
        return [json.loads(line) for line in response.text.splitlines()][0]
    first=send({'prompt':'PRIVATE_PROMPT'},'activity-send')
    duplicate=send({'prompt':'PRIVATE_PROMPT'},'activity-send')
    assert first['generationRunId']==duplicate['generationRunId']
    edited=send({'prompt':'PRIVATE_EDIT','edit_message_id':first['userMessage']['id']},'activity-edit')
    retried=send({'retry_message_id':first['userMessage']['id']},'activity-retry')
    assert c.get(f"/api/generation-runs/{retried['generationRunId']}/stream",params={
        'conversation_id':cid,'assistant_message_id':retried['assistantMessageId']}).status_code==200
    actions=[r for r in rows(uid) if r.event_type in {'message.sent','message.edited','message.retried'}]
    assert Counter(r.event_type for r in actions)=={'message.sent':1,'message.edited':1,'message.retried':1}
    expected={'message.sent':first,'message.edited':edited,'message.retried':retried}
    for row in actions:
        event=json.loads(row.diagnostic_envelope)
        assert row.resource_id==expected[row.event_type]['userMessage']['id']
        assert event['generation_run_id']==expected[row.event_type]['generationRunId']
        assert (event['conversation_id'],event['project_id'],event['actor_user_id'],event['subject_user_id'])==(cid,pid,uid,uid)
        assert 'PRIVATE_' not in row.diagnostic_envelope


def test_stop_records_confirmed_outcome_only_once(authenticated_client):
    ids=_seed_generation(authenticated_client)
    url=f"/api/messages/{ids['assistant_message_id']}/stop-generation"
    assert authenticated_client.post(url).json()['generation']['status']=='stopped'
    assert authenticated_client.post(url).json()['generation']['status']=='stopped'
    events=[r for r in rows(ids['user_id']) if r.event_type=='generation.stopped']
    assert len(events)==1
    event=json.loads(events[0].diagnostic_envelope)
    assert event['generation_run_id']==ids['run_id'] and event['conversation_id']==ids['conversation_id']


def test_foreign_mutations_and_rejected_generation_do_not_emit_success(authenticated_client):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    assert c.post(f'/api/conversations/{cid}/stream',data={'prompt':''}).status_code==422
    with SessionLocal() as db:
        other=User(login='foreign-activity',email='foreign-activity@example.invalid',password_hash='synthetic')
        db.add(other);db.flush();chat=Conversation(user_id=other.id,title='PRIVATE_FOREIGN');db.add(chat);db.commit();foreign=chat.id
    before=[r.id for r in rows(uid)]
    assert c.patch(f'/api/conversations/{foreign}',json={'title':'Other'}).status_code==404
    assert c.post(f'/api/conversations/{foreign}/stream',data={'prompt':'PRIVATE_FOREIGN'}).status_code==404
    assert [r.id for r in rows(uid)]==before
    with SessionLocal() as db:assert not list(db.scalars(select(ActivityEvent).where(ActivityEvent.resource_id==foreign)))
