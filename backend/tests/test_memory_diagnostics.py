import asyncio
import json
from dataclasses import replace
from datetime import datetime,timedelta,timezone
from app.core import diagnostic_context as dc
from app.core.database import SessionLocal
from app.chat.memory_tasks import MemoryTaskManager
from app.generation import generation_worker as worker
from app.providers import chat_providers
from test_memory_concurrency import sourced_job
from test_memory_extraction import FakeGroq,MemoryExtractionCompletions
from test_context_diagnostics import events


def test_memory_job_carries_context_validates_and_saves_once(authenticated_client,monkeypatch,caplog):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    text='Запомни: database PostgreSQL'
    job=sourced_job('diagnostic',uid,cid,text)
    root=replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid,generation_run_id=job.run_id)
    provider=MemoryExtractionCompletions({text:{'project':{'database':'OPAQUE_MEMORY_CANARY'},'preferences':{},'decisions':[]}})
    monkeypatch.setattr(chat_providers,'client',FakeGroq(provider))
    async def run():
        for _ in range(2):
            manager=MemoryTaskManager()
            with dc.diagnostic_scope(root):assert manager.submit(job,worker._process_memory_job)
            await manager.drain()
    asyncio.run(run())
    assert len(provider.extraction_calls)==1
    queued=events(caplog,'MEMORY_JOB_QUEUED');saved=events(caplog,'MEMORY_PATCH_SAVED')
    assert len(queued)==2 and len(saved)==1
    assert saved[0]['metadata']['applied_count']==1 and saved[0]['generation_run_id']==job.run_id
    assert saved[0]['request_id']==root.request_id and events(caplog,'MEMORY_PATCH_VALIDATED')
    assert any(e['metadata']['reason']=='duplicate' for e in events(caplog,'MEMORY_EXTRACTION_SKIPPED'))
    assert 'OPAQUE_MEMORY_CANARY' not in json.dumps([*saved,*events(caplog,'MEMORY_PATCH_VALIDATED')])


def test_memory_reports_freshness_rejection_after_successful_commit(authenticated_client,monkeypatch,caplog):
    from app.chat.memory import upsert_preference_memory
    from test_memory_provenance import make_source
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    text='Запомни язык Python';job=sourced_job('freshness',uid,cid,text)
    with SessionLocal() as db:
        newer=make_source(db,uid,datetime.now(timezone.utc)+timedelta(days=1),conversation_id=cid);db.commit()
        upsert_preference_memory(db,uid,'language','newer',source=newer)
    provider=MemoryExtractionCompletions({text:{'project':{},'preferences':{'language':'older'},'decisions':[]}})
    monkeypatch.setattr(chat_providers,'client',FakeGroq(provider))
    async def run():
        manager=MemoryTaskManager();manager.submit(job,worker._process_memory_job);await manager.drain()
    asyncio.run(run())
    saved,=events(caplog,'MEMORY_PATCH_SAVED')
    assert saved['metadata']['stale_count']==1 and saved['metadata'].get('applied_count',0)==0
    assert events(caplog,'MEMORY_EXTRACTION_FINISHED')[-1]['status']=='success'


def test_nonextractable_text_reports_skip_without_dispatch(authenticated_client,caplog):
    uid=authenticated_client.get('/api/auth/me').json()['user']['id']
    asyncio.run(worker._extract_and_store_memory(uid,'Hello'))
    finished,=events(caplog,'MEMORY_EXTRACTION_FINISHED')
    assert finished['status']=='skipped' and finished['metadata']['extraction_attempt_count']==0
    assert finished['metadata']['reason']=='not_extractable'


def test_parallel_memory_jobs_keep_their_own_operation_context(authenticated_client,monkeypatch,caplog):
    from app.core.models import User,Conversation
    from uuid import uuid4
    uid=authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as db:
        other=User(login='parallel-'+uuid4().hex,email=uuid4().hex+'@example.invalid',password_hash='synthetic');db.add(other);db.commit();other_uid=other.id
        conversations=[Conversation(user_id=owner,title='Synthetic') for owner in [uid,other_uid]]
        db.add_all(conversations);db.commit();cids=[conversation.id for conversation in conversations]
    jobs=[sourced_job(str(index),owner,cid,'Запомни database '+str(index)) for index,(owner,cid) in enumerate(zip([uid,other_uid],cids))]
    roots=[replace(dc.DiagnosticContext.for_request(),user_id=job.user_id,conversation_id=job.conversation_id,generation_run_id=job.run_id) for job in jobs]
    provider=MemoryExtractionCompletions({job.text:{'project':{'database':'SQLite'},'preferences':{},'decisions':[]} for job in jobs})
    monkeypatch.setattr(chat_providers,'client',FakeGroq(provider))
    async def run():
        manager=MemoryTaskManager(concurrency=2)
        for job,root in zip(jobs,roots):
            with dc.diagnostic_scope(root):assert manager.submit(job,worker._process_memory_job)
        await manager.drain()
    asyncio.run(run())
    saved=events(caplog,'MEMORY_PATCH_SAVED')
    assert len(saved)==2
    assert {(e['user_id'],e['generation_run_id'],e['request_id'],e['correlation_id']) for e in saved}=={
        (root.user_id,root.generation_run_id,root.request_id,root.correlation_id) for root in roots}


def test_provider_failure_does_not_claim_invalid_patch_validation(authenticated_client,monkeypatch,caplog):
    uid=authenticated_client.get('/api/auth/me').json()['user']['id'];text='Запомни database PostgreSQL'
    provider=MemoryExtractionCompletions(failing_messages={text})
    monkeypatch.setattr(chat_providers,'client',FakeGroq(provider))
    asyncio.run(worker._extract_and_store_memory(uid,text))
    finished,=events(caplog,'MEMORY_EXTRACTION_FINISHED')
    assert finished['status']=='error' and finished['metadata']['reason']=='extraction_failed_or_invalid'
    assert not events(caplog,'MEMORY_PATCH_VALIDATED') and not events(caplog,'MEMORY_PATCH_SAVED')
