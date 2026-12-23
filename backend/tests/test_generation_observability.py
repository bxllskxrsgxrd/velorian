import json
from app.providers import chat_providers
from app.core.database import SessionLocal
from app.core.models import GenerationRun
from test_api import FakeGroq
from test_context_diagnostics import events


def test_committed_run_transitions_and_reconnect_do_not_repeat_ai(authenticated_client,monkeypatch,caplog):
    monkeypatch.setattr(chat_providers,'client',FakeGroq())
    c=authenticated_client;cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    response=c.post(f'/api/conversations/{cid}/stream',data={'prompt':'OPAQUE_PROMPT'},headers={'X-Request-ID':'lifecycle-unique'})
    assert '"type": "done"' in response.text
    meta=json.loads(response.text.splitlines()[0]);rid=meta['generationRunId']
    assert c.post(f'/api/conversations/{cid}/stream',data={'prompt':'OPAQUE_PROMPT'},headers={'X-Request-ID':'lifecycle-unique'}).status_code==200
    assert c.get(f'/api/generation-runs/{rid}/stream',params={'conversation_id':cid,'assistant_message_id':meta['assistantMessageId']}).status_code==200
    transitions=[event for event in events(caplog,'GENERATION_STATE_CHANGED') if event['generation_run_id']==rid]
    assert [event['status'] for event in transitions]==['queued','running','completed']
    assert transitions[-1]['metadata']['run_elapsed_ms']>=0
    assert len(events(caplog,'AI_CALL_STARTED'))==1 and len(events(caplog,'AI_FIRST_CONTENT'))==1
    assert 'OPAQUE_PROMPT' not in json.dumps(transitions)


def test_orphan_recovery_does_not_invent_elapsed_time(authenticated_client,caplog):
    from app.generation.generation_runs import interrupt_orphaned_generation_runs
    from app.generation.generation_tasks import _log_interrupted_generation_runs
    from test_independent_generations import _seed_generation
    ids=_seed_generation(authenticated_client)
    changed=interrupt_orphaned_generation_runs(user_id=ids['user_id'],conversation_id=ids['conversation_id'],run_id=ids['run_id'])
    assert changed==[ids['run_id']]
    _log_interrupted_generation_runs(changed)
    recovered=[event for event in events(caplog,'GENERATION_STATE_CHANGED') if event['status']=='interrupted']
    assert len(recovered)==1 and recovered[0]['metadata']['run_elapsed_ms'] is None
    legacy=[json.loads(record.getMessage()) for record in caplog.records
        if record.name=='velorian.observability' and '"event":"GENERATION_INTERRUPTED"' in record.getMessage()]
    assert legacy and legacy[-1].get('latency_ms') is None
    with SessionLocal() as db:assert db.get(GenerationRun,ids['run_id']).status=='interrupted'


def test_compact_retry_has_separate_ttft_and_canonical_usage(authenticated_client,monkeypatch,caplog):
    from sqlalchemy import select
    from app.core.models import AIUsageEvent
    from test_api import ContextRejectingCompletions
    sdk=ContextRejectingCompletions();monkeypatch.setattr(chat_providers,'client',FakeGroq(sdk))
    c=authenticated_client;cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    assert '"type": "done"' in c.post(f'/api/conversations/{cid}/stream',data={'prompt':'First'}).text
    caplog.clear()
    assert '"type": "done"' in c.post(f'/api/conversations/{cid}/stream',data={'prompt':'Next'}).text
    starts=events(caplog,'AI_CALL_STARTED');finishes=events(caplog,'AI_PROVIDER_ATTEMPT_FINISHED')
    assert len(starts)==len(finishes)==2 and len(sdk.calls)==3
    assert [f['metadata']['attempt'] for f in finishes]==['full','compact']
    assert finishes[0]['error_code']=='AI_BAD_REQUEST'
    assert finishes[0]['metadata'].get('ttft_ms') is None and finishes[1]['metadata']['ttft_ms']>=0
    first,=events(caplog,'AI_FIRST_CONTENT');assert first['usage_event_id']==finishes[1]['usage_event_id']
    identities={e['usage_event_id'] for e in starts};assert len(identities)==2
    assert identities=={e['usage_event_id'] for e in finishes}=={e['usage_event_id'] for e in events(caplog,'AI_USAGE_RECORDED')}
    assert len({e['correlation_id'] for e in starts+finishes})==1
    with SessionLocal() as db:assert len(list(db.scalars(select(AIUsageEvent).where(AIUsageEvent.id.in_(identities)))))==2


def test_recovery_keeps_persisted_root_without_borrowing_another_request(authenticated_client,caplog):
    from dataclasses import replace
    from app.core import diagnostic_context as dc
    from app.generation.generation_runs import interrupt_orphaned_generation_runs
    from test_independent_generations import _seed_generation
    ids=_seed_generation(authenticated_client)
    origin=dc.DiagnosticContext.for_request()
    with SessionLocal() as db:
        run=db.get(GenerationRun,ids['run_id']);run.diagnostic_correlation_id=origin.correlation_id;db.commit()
    other=replace(dc.DiagnosticContext.for_request(),user_id=ids['user_id'])
    with dc.diagnostic_scope(other):
        assert interrupt_orphaned_generation_runs(user_id=ids['user_id'],run_id=ids['run_id'])==[ids['run_id']]
    event,=[e for e in events(caplog,'GENERATION_STATE_CHANGED') if e['status']=='interrupted']
    assert event['correlation_id']==origin.correlation_id and event['generation_run_id']==ids['run_id']
    assert event['request_id'] is None and event['parent_event_id'] is None
    assert event['metadata']['run_elapsed_ms'] is None
