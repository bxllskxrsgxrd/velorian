import asyncio
import json
from dataclasses import replace
from threading import Event
import pytest
from prometheus_client import CollectorRegistry
from app.core import diagnostic_context as dc,observability
from app.core.database import SessionLocal
from app.core.models import Message
from app.chat import chat_context
from app.generation import generation_worker as worker
from test_context_diagnostics import events


def test_context_failure_emits_safe_code_and_preserves_exception(authenticated_client,monkeypatch,caplog):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    class OpaqueError(RuntimeError):
        @property
        def code(self):raise OSError('OPAQUE_CODE_PROPERTY')
    original=OpaqueError('OPAQUE_EXCEPTION_CANARY')
    def fail(*a,**k):raise original
    monkeypatch.setattr(chat_context,'retrieve_chunks',fail)
    with SessionLocal() as db:
        msg=Message(conversation_id=cid,role='user',content='OPAQUE_PROMPT',status='done');db.add(msg);db.commit()
        with pytest.raises(RuntimeError) as caught:chat_context.build_chat_context(db,cid,uid,msg.content,msg)
    assert caught.value is original
    finish,=events(caplog,'CONTEXT_BUILD_FINISHED')
    assert finish['status']=='error' and finish['error_code']=='INTERNAL_ERROR'
    assert 'OPAQUE_' not in json.dumps(finish)


@pytest.mark.parametrize('fault',['overflow','exception'])
def test_context_still_returns_when_diagnostic_sink_is_unavailable(authenticated_client,monkeypatch,fault):
    from app.core.telemetry_writer import BoundedWriter
    from app.core.telemetry_metrics import WriterMetrics
    from app.core.jsonl_telemetry import SnapshotQueueHandler
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    release,entered=Event(),Event();writer=None;handler=None
    if fault=='exception':
        def fail(*a,**k):raise OSError('OPAQUE_SINK_ERROR')
        monkeypatch.setattr(observability.structured_logger,'log',fail)
    else:
        metrics=WriterMetrics(CollectorRegistry())
        def blocked(batch):entered.set();assert release.wait(5);return len(batch)
        writer=BoundedWriter('jsonl',capacity=2,batch_size=1,flush_interval=.01,consume=blocked,metrics=metrics);writer.start()
        handler=SnapshotQueueHandler(writer,observability.SafeProductionFormatter(),1)
        observability.structured_logger.addHandler(handler)
        assert writer.submit('{}') and entered.wait(1)
        assert writer.submit('{}') and writer.submit('{}')
    try:
        with SessionLocal() as db:
            msg=Message(conversation_id=cid,role='user',content='Synthetic prompt',status='done');db.add(msg);db.commit()
            result=chat_context.build_chat_context(db,cid,uid,msg.content,msg)
            assert result[0][-1]['content']=='Synthetic prompt'
        if writer:assert metrics.dropped.labels('jsonl','overflow')._value.get()>=2
    finally:
        release.set()
        if writer:
            observability.structured_logger.removeHandler(handler)
            assert asyncio.run(writer.shutdown(2))


def test_memory_cancel_does_not_emit_saved_patch(authenticated_client,monkeypatch,caplog):
    uid=authenticated_client.get('/api/auth/me').json()['user']['id']
    async def run():
        entered=asyncio.Event()
        async def blocked(*a,**k):entered.set();await asyncio.Event().wait()
        monkeypatch.setattr(worker,'_extract_memory_patch',blocked)
        root=replace(dc.DiagnosticContext.for_request(),user_id=uid)
        with dc.diagnostic_scope(root):task=asyncio.create_task(worker._extract_and_store_memory(uid,'Запомни database PostgreSQL'))
        await entered.wait();task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
    asyncio.run(run())
    event,=events(caplog,'MEMORY_EXTRACTION_FINISHED')
    assert event['status']=='cancelled' and 'applied_count' not in event['metadata']
    assert not events(caplog,'MEMORY_PATCH_SAVED')


def test_memory_rollback_does_not_claim_tentative_writes_as_committed(authenticated_client,monkeypatch,caplog):
    from app.chat.memory import read_user_memory
    uid=authenticated_client.get('/api/auth/me').json()['user']['id']
    async def patch(*a,**k):return {'project':{'database':'OPAQUE_MEMORY'},'preferences':{'language':'ru'},'decisions':[]}
    def fail(*a,**k):raise RuntimeError('OPAQUE_ROLLBACK')
    monkeypatch.setattr(worker,'_extract_memory_patch',patch)
    monkeypatch.setattr(worker,'upsert_preference_memory',fail)
    asyncio.run(worker._extract_and_store_memory(uid,'Запомни database PostgreSQL'))
    assert not events(caplog,'MEMORY_PATCH_SAVED')
    finished,=events(caplog,'MEMORY_EXTRACTION_FINISHED')
    assert finished['status']=='error' and 'applied_count' not in finished['metadata']
    assert 'OPAQUE_' not in json.dumps(finished)
    with SessionLocal() as db:assert read_user_memory(db,uid)=={'project':{},'preferences':{},'decisions':[]}


def test_compact_retry_has_separate_aggregate_without_extra_calls(authenticated_client,monkeypatch,caplog):
    from app.providers import chat_providers
    from test_api import FakeGroq,ContextRejectingCompletions
    provider=ContextRejectingCompletions();monkeypatch.setattr(chat_providers,'client',FakeGroq(provider))
    c=authenticated_client;cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    for prompt in ['First','Next']:
        assert '"type": "done"' in c.post(f'/api/conversations/{cid}/stream',data={'prompt':prompt}).text
    retry,=events(caplog,'CONTEXT_COMPACT_RETRY')
    assert retry['metadata']['attempt']=='compact' and retry['metadata']['before_count']>retry['metadata']['after_count']
    assert len(provider.calls)==3 and retry['generation_run_id']
