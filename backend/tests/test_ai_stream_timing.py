import asyncio
from contextlib import aclosing
from dataclasses import replace
from uuid import uuid4
import pytest
from app.core import diagnostic_context as dc
from app.core.errors import AppError
from app.generation import generation_worker as worker
from app.providers.chat_providers import ProviderUsageState
from app.core.models import GenerationRunStatus
from groq_cleanup_transport import groq_transport
from test_context_diagnostics import events


@pytest.mark.parametrize('before_first',[False,True])
def test_local_sdk_cancellation_preserves_ttft_and_closes_response(authenticated_client,monkeypatch,caplog,before_first):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    root=replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid)
    async def run():
        with dc.diagnostic_scope(root):
            async with groq_transport(monkeypatch,uid,cid,mode='before-first' if before_first else 'blocked') as h:
                async def consume():
                    async with aclosing(h.deltas()) as stream:
                        async for _ in stream:pass
                task=asyncio.create_task(consume());await asyncio.wait_for(h.waiting.wait(),1)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):await task
                assert h.closed and h.response.is_closed and h.requests==1
    c.portal.call(run)
    finished,=events(caplog,'AI_PROVIDER_ATTEMPT_FINISHED')
    assert finished['status']=='cancelled' and finished['metadata']['dispatch_state']=='confirmed'
    if before_first:
        assert finished['metadata']['ttft_ms'] is None and not events(caplog,'AI_FIRST_CONTENT')
    else:assert finished['metadata']['ttft_ms']>=0 and len(events(caplog,'AI_FIRST_CONTENT'))==1


def test_local_sdk_timeout_before_content_keeps_unknown_ttft(authenticated_client,monkeypatch,caplog):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    monkeypatch.setattr(worker,'GENERATION_FIRST_CHUNK_TIMEOUT_SECONDS',.01)
    state=ProviderUsageState()
    async def run():
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid)):
            async with groq_transport(monkeypatch,uid,cid,mode='before-first') as h:
                from app.providers import chat_providers
                p=chat_providers._chat_providers()
                stream=chat_providers._stream_ai_deltas([{'role':'user','content':'OPAQUE_PROMPT'}],uid,cid,False,p.resolve_model('gpt-oss-120b'),
                    providers=p,task_type='chat',prompt_version='chat:v1',usage_state=state,correlation_id=str(uuid4()))
                async with aclosing(worker._stream_with_generation_timeouts(stream,deadline=asyncio.get_running_loop().time()+5,
                    usage_state=state,cancel_status=lambda:GenerationRunStatus.STOPPED)) as wrapped:
                    with pytest.raises(AppError) as caught:await anext(wrapped)
                assert caught.value.code=='AI_FIRST_CHUNK_TIMEOUT' and h.closed
    c.portal.call(run)
    finished,=events(caplog,'AI_PROVIDER_ATTEMPT_FINISHED')
    assert finished['status']=='error' and finished['error_code']=='AI_FIRST_CHUNK_TIMEOUT'
    assert finished['metadata']['ttft_ms'] is None and not events(caplog,'AI_FIRST_CONTENT')


@pytest.mark.parametrize('fault',['overflow','exception'])
@pytest.mark.parametrize('bad_chunk',[False,True])
def test_failed_diagnostic_writer_cannot_change_sdk_result_or_cleanup(authenticated_client,monkeypatch,fault,bad_chunk):
    from threading import Event
    from prometheus_client import CollectorRegistry
    from app.core import observability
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
    async def run():
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid)):
            async with groq_transport(monkeypatch,uid,cid,mode='bad-chunk' if bad_chunk else 'normal') as h:
                if bad_chunk:
                    with pytest.raises(AttributeError):
                        async for _ in h.deltas():pass
                else:assert [part async for part in h.deltas()]==['partial']
                assert h.closed and h.response.is_closed and h.requests==1
    try:
        c.portal.call(run)
        if writer:assert metrics.dropped.labels('jsonl','overflow')._value.get()>=2
    finally:
        release.set()
        if writer:
            observability.structured_logger.removeHandler(handler)
            assert asyncio.run(writer.shutdown(2))


def test_call_elapsed_includes_owned_close_without_inflating_provider_interval(authenticated_client,monkeypatch,caplog):
    from app.providers import call_diagnostics
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    clock={'now':100.0};monkeypatch.setattr(call_diagnostics,'clock',lambda:clock['now'])
    async def run():
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid)):
            async with groq_transport(monkeypatch,uid,cid,mode='before-first',slow_close=True) as h:
                async def consume():
                    async for _ in h.deltas():pass
                task=asyncio.create_task(consume())
                try:
                    await asyncio.wait_for(h.waiting.wait(),1)
                    clock['now']=103;task.cancel()
                    await asyncio.wait_for(h.closing.wait(),1)
                    assert not task.done()
                    clock['now']=110;h.release.set()
                    with pytest.raises(asyncio.CancelledError):await task
                    assert h.closed
                finally:
                    h.release.set()
                    if not task.done():
                        task.cancel()
                        try:await task
                        except asyncio.CancelledError:pass
    c.portal.call(run)
    finished,=events(caplog,'AI_PROVIDER_ATTEMPT_FINISHED')
    assert finished['metadata']['provider_elapsed_ms']==3000 and finished['metadata']['call_elapsed_ms']==10000
