import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4
import pytest
from app.core import diagnostic_context as dc
from app.providers import chat_providers as providers,paid_calls
from test_context_diagnostics import events


@pytest.mark.parametrize('provider',['groq','gemini'])
def test_stream_ttft_ignores_service_and_whitespace_chunks(authenticated_client,monkeypatch,caplog,provider):
    uid=authenticated_client.get('/api/auth/me').json()['user']['id'];cid=str(uuid4())
    clock={'now':100.0};monkeypatch.setattr(providers.time,'perf_counter',lambda:clock['now'])
    async def stream():
        for at,text in [(103,None),(104,'  '),(106,'OPAQUE_CONTENT')]:
            clock['now']=at
            if provider=='groq':yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text),finish_reason=None)])
            else:yield SimpleNamespace(text=text,candidates=[])
        clock['now']=109
    async def create(**kwargs):clock['now']=102;return stream()
    monkeypatch.setattr(providers,'client',SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    monkeypatch.setattr(providers,'gemini_client',SimpleNamespace(models=SimpleNamespace(generate_content_stream=create)))
    api=providers._chat_providers();model=api.resolve_model('gpt-oss-120b' if provider=='groq' else 'gemini-3.8-flash')
    root=replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid,generation_run_id=str(uuid4()))
    async def run():
        with dc.diagnostic_scope(root):
            return [text async for text in providers._stream_ai_deltas([{'role':'user','content':'OPAQUE_PROMPT'}],uid,cid,False,model,
                providers=api,task_type='chat',prompt_version='chat:v1',correlation_id=str(uuid4()),run_id=root.generation_run_id)]
    assert asyncio.run(run())==['  ','OPAQUE_CONTENT']
    first,=events(caplog,'AI_FIRST_CONTENT')
    assert first['metadata']['ttft_ms']==6000 and first['metadata']['provider']==provider
    finish,=events(caplog,'AI_PROVIDER_ATTEMPT_FINISHED')
    assert finish['metadata']['ttft_ms']==6000 and finish['metadata']['provider_elapsed_ms']==9000
    assert finish['usage_event_id']==first['usage_event_id'] and finish['correlation_id']==root.correlation_id
    assert len(events(caplog,'AI_CALL_STARTED'))==1
    assert 'OPAQUE_' not in json.dumps([first,finish])


def test_budget_denial_emits_admission_without_provider_attempt(authenticated_client,monkeypatch,caplog):
    from app.core.config import settings
    monkeypatch.setattr(paid_calls,'settings',replace(settings,ai_paid_calls_enabled=False))
    uid=authenticated_client.get('/api/auth/me').json()['user']['id'];dispatched=[]
    async def create(**options):dispatched.append(options);return object()
    async def run():
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid)):
            with pytest.raises(Exception):await paid_calls.completion(create,{'model':settings.groq_model},user_id=uid,
                correlation_id=str(uuid4()),purpose='title',event_id=str(uuid4()))
    asyncio.run(run())
    assert not dispatched and not events(caplog,'AI_CALL_STARTED') and not events(caplog,'AI_PROVIDER_ATTEMPT_FINISHED')
    admission,=events(caplog,'AI_ADMISSION_DECISION')
    assert admission['status']=='denied' and admission['error_code']=='AI_PAID_CALLS_DISABLED'


@pytest.mark.parametrize('provider',['groq','gemini'])
@pytest.mark.parametrize('timed_out',[False,True])
def test_failure_before_content_preserves_unknown_ttft_and_original_error(authenticated_client,monkeypatch,caplog,provider,timed_out):
    uid=authenticated_client.get('/api/auth/me').json()['user']['id'];cid=str(uuid4())
    original=TimeoutError('OPAQUE_PROVIDER_EXCEPTION') if timed_out else RuntimeError('OPAQUE_PROVIDER_EXCEPTION')
    async def create(**_):raise original
    monkeypatch.setattr(providers,'client',SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    monkeypatch.setattr(providers,'gemini_client',SimpleNamespace(models=SimpleNamespace(generate_content_stream=create)))
    api=providers._chat_providers();model=api.resolve_model('gpt-oss-120b' if provider=='groq' else 'gemini-3.8-flash')
    async def run():
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid)):
            with pytest.raises(type(original)) as caught:
                async for _ in providers._stream_ai_deltas([],uid,cid,False,model,providers=api,task_type='chat',prompt_version='chat:v1',correlation_id=str(uuid4())):pass
            assert caught.value is original
    asyncio.run(run())
    finish,=events(caplog,'AI_PROVIDER_ATTEMPT_FINISHED')
    assert finish['metadata']['ttft_ms'] is None and finish['metadata']['dispatch_state']=='unconfirmed'
    assert finish['error_code']==('AI_TIMEOUT' if timed_out else 'AI_ERROR')
    assert not events(caplog,'AI_FIRST_CONTENT') and not events(caplog,'AI_PROVIDER_INTERACTION_CONFIRMED')
    assert 'OPAQUE_' not in json.dumps(finish)


def test_parallel_auxiliary_attempts_keep_user_root_and_usage_identity(authenticated_client,caplog):
    roots=[replace(dc.DiagnosticContext.for_request(),user_id=str(uuid4())) for _ in range(2)]
    identities=[str(uuid4()) for _ in roots]
    async def run():
        arrived=[asyncio.Event(),asyncio.Event()]
        async def attempt(index):
            async def create(**_):
                arrived[index].set();await arrived[1-index].wait()
                return SimpleNamespace(choices=[])
            with dc.diagnostic_scope(roots[index]):
                await paid_calls.completion(create,{'model':'openai/gpt-oss-120b'},user_id=roots[index].user_id,
                    correlation_id=str(uuid4()),purpose='memory',event_id=identities[index])
        await asyncio.gather(attempt(0),attempt(1))
    asyncio.run(run())
    for kind in ['AI_ADMISSION_DECISION','AI_CALL_STARTED','AI_PROVIDER_INTERACTION_CONFIRMED','AI_PROVIDER_ATTEMPT_FINISHED']:
        observed=events(caplog,kind);assert len(observed)==2
        for root,identity in zip(roots,identities):
            event,=[e for e in observed if e['user_id']==root.user_id]
            assert event['usage_event_id']==identity and event['correlation_id']==root.correlation_id
            assert event['request_id']==root.request_id and event['generation_run_id'] is None


@pytest.mark.parametrize('purpose',['title','summary','memory','vision'])
def test_auxiliary_completion_has_attempt_identity_and_unknown_ttft(authenticated_client,monkeypatch,caplog,purpose):
    from app.core.config import settings
    uid=authenticated_client.get('/api/auth/me').json()['user']['id'];identity=str(uuid4())
    async def create(**_):return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='OPAQUE_REPLY'),finish_reason='stop')])
    async def run():
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid)):
            return await paid_calls.completion(create,{'model':settings.groq_model},user_id=uid,correlation_id=str(uuid4()),
                purpose=purpose,event_id=identity,attempt='retry-2' if purpose=='summary' else 'full')
    result=asyncio.run(run());assert result.choices[0].message.content=='OPAQUE_REPLY'
    finish,=events(caplog,'AI_PROVIDER_ATTEMPT_FINISHED')
    assert finish['usage_event_id']==identity and finish['generation_run_id'] is None
    assert finish['metadata']['purpose']==purpose and finish['metadata']['ttft_ms'] is None
    assert finish['metadata']['finish_reason']=='stop' and 'OPAQUE_REPLY' not in json.dumps(finish)
    if purpose=='summary':assert finish['metadata']['attempt']=='retry' and finish['metadata']['retry_index']==2


def test_cancelled_admission_does_not_claim_policy_denial_or_dispatch(authenticated_client,monkeypatch,caplog):
    uid=authenticated_client.get('/api/auth/me').json()['user']['id'];dispatched=[]
    async def create(**options):dispatched.append(options)
    async def run():
        entered=asyncio.Event()
        async def begin(**_):entered.set();await asyncio.Event().wait()
        monkeypatch.setattr(paid_calls,'begin',begin)
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid)):
            task=asyncio.create_task(paid_calls.completion(create,{'model':'openai/gpt-oss-120b'},user_id=uid,
                correlation_id=str(uuid4()),purpose='title',event_id=str(uuid4())))
            await entered.wait();task.cancel()
            with pytest.raises(asyncio.CancelledError):await task
    asyncio.run(run())
    admission,=events(caplog,'AI_ADMISSION_DECISION')
    assert admission['status']=='cancelled' and admission['metadata']['reserved_units'] is None
    assert not dispatched and not events(caplog,'AI_CALL_STARTED') and not events(caplog,'AI_PROVIDER_ATTEMPT_FINISHED')
