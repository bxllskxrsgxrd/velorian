"""A saturated/failed Activity sink cannot veto business, Security Audit or AI Usage."""
import asyncio
from threading import Event
from uuid import uuid4
import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import select
from app.core import observability
from app.core.database import SessionLocal
from app.core.models import AIUsageEvent, SecurityAuditEvent, Conversation
from app.core.activity_telemetry import activity_snapshot,persist_activity_batch
from app.core.telemetry_metrics import WriterMetrics
from app.core.telemetry_writer import BoundedWriter


@pytest.mark.parametrize('saturated',[False,True])
def test_activity_sink_failure_does_not_veto_committed_actions(authenticated_client,monkeypatch,saturated):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    entered,release=Event(),Event();metrics=WriterMetrics(CollectorRegistry())
    def unavailable():raise OSError('PRIVATE_SQL_CONNECTION')
    def consume(batch):
        entered.set()
        if saturated:assert release.wait(5)
        return persist_activity_batch(batch,unavailable)
    writer=BoundedWriter('sql',capacity=2,batch_size=1,flush_interval=.01,consume=consume,metrics=metrics)
    original=observability._sql_writer;writer.start();monkeypatch.setattr(observability,'_sql_writer',writer)
    try:
        snapshot=activity_snapshot(user_id=uid,event_type='auth.login',resource_type='user',resource_id=uid)
        assert writer.submit(snapshot) and entered.wait(1)
        if saturated:assert writer.submit(snapshot) and writer.submit(snapshot)
        response=c.post('/api/conversations',json={'title':'Synthetic'})
        assert response.status_code==200;cid=response.json()['conversation']['id']
        name='delivery-'+uuid4().hex
        created=c.post('/api/auth/register',json={'login':name,'email':name+'@example.invalid','password':'synthetic-password'})
        assert created.status_code==200;new_uid=created.json()['user']['id']
        usage_id=str(uuid4())
        assert observability.record_ai_usage_event(event_id=usage_id,user_id=uid,conversation_id=cid,correlation_id=None,
            purpose='chat',task_type='chat',provider='groq',model='synthetic',prompt_version='chat:v1',reasoning_effort=None,
            status='success',input_tokens=10,output_tokens=5,cached_tokens=None,latency_ms=1,
            pricing={'groq':{'synthetic':{'input_per_million_usd':'1','output_per_million_usd':'1'}}})
        with SessionLocal() as db:
            assert db.get(Conversation,cid).user_id==uid
            assert db.scalar(select(SecurityAuditEvent.id).where(SecurityAuditEvent.subject_user_id==new_uid))
            assert str(db.get(AIUsageEvent,usage_id).estimated_cost_usd)=='0.00001500'
    finally:
        release.set();assert asyncio.run(writer.shutdown(2))
        monkeypatch.setattr(observability,'_sql_writer',original)
    assert metrics.dropped.labels('sql','write_error')._value.get()>=1
    if saturated:assert metrics.dropped.labels('sql','overflow')._value.get()>=1
