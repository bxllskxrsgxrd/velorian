import json
from dataclasses import replace
from uuid import uuid4
import pytest
from app.chat import chat_context as context
from app.core import diagnostic_context as dc
from app.core.database import SessionLocal
from app.core.models import Message, BranchSummary, StructuredMemoryItem, KnowledgeItem


def events(caplog,kind):
    result=[]
    for record in caplog.records:
        if record.name!='velorian.observability':continue
        data=json.loads(record.getMessage())
        data=data.get('diagnostic',data)
        if data.get('event_type')==kind:result.append(data)
    return result


@pytest.mark.parametrize('summary',[False,True])
def test_context_reports_estimates_history_and_summary_without_content(authenticated_client,monkeypatch,caplog,summary):
    from app.chat.branch_summaries import _attach_branch_summary_protected_facts,_new_branch_summary_protected_facts,_add_branch_summary_entity
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    monkeypatch.setattr(context,'settings',replace(context.settings,history_token_budget=5))
    root=replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid,generation_run_id=str(uuid4()))
    with SessionLocal() as db:
        a=Message(conversation_id=cid,role='user',content='PRIVATE_OLD'*20,status='done');db.add(a);db.flush()
        b=Message(conversation_id=cid,role='assistant',content='PRIVATE_REPLY',status='done',reply_to_id=a.id);db.add(b);db.flush()
        current=Message(conversation_id=cid,role='user',content='PRIVATE_PROMPT',status='done',reply_to_id=b.id);db.add(current)
        if summary:
            facts=_new_branch_summary_protected_facts();_add_branch_summary_entity(facts,'PRIVATE_ENTITY')
            db.add(BranchSummary(conversation_id=cid,branch_anchor_message_id=a.id,summarized_through_message_id=b.id,
                summary_text=_attach_branch_summary_protected_facts('PRIVATE_SUMMARY',facts)))
        db.commit()
        with dc.diagnostic_scope(root):result=context.build_chat_context(db,cid,uid,current.content,current)
    start,=events(caplog,'CONTEXT_BUILD_STARTED');finish,=events(caplog,'CONTEXT_BUILD_FINISHED')
    assert finish['status']=='success' and finish['duration_ms']>=0
    assert start['correlation_id']==finish['correlation_id']==root.correlation_id
    assert finish['generation_run_id']==root.generation_run_id
    m=finish['metadata'];assert m['summary_count']==int(summary)
    assert m['estimated_input_tokens']==sum(m[k] for k in ('estimated_system_tokens','estimated_summary_tokens',
        'estimated_history_tokens','estimated_memory_tokens','estimated_document_tokens','estimated_knowledge_tokens','estimated_user_tokens'))
    if not summary:assert m['excluded_count']==2 and m['reason']=='history_budget'
    else:assert events(caplog,'CONTEXT_PROTECTED_FACTS')[0]['metadata']['entity_count']==1
    assert 'PRIVATE_' not in json.dumps([*events(caplog,'CONTEXT_BUILD_FINISHED'),*events(caplog,'CONTEXT_PROTECTED_FACTS')])


def test_memory_retrieval_counts_dedup_without_changing_results(authenticated_client,caplog):
    from app.chat.memory import retrieve_relevant_memory
    uid=authenticated_client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as db:
        db.add_all([StructuredMemoryItem(user_id=uid,category='decisions',value='PRIVATE_DATABASE PostgreSQL') for _ in range(2)])
        db.commit()
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid)):
            result=retrieve_relevant_memory(db,uid,'PostgreSQL')
    assert len(result)==1
    event,=events(caplog,'MEMORY_RETRIEVAL_FINISHED')
    assert event['metadata']['candidate_count']==2 and event['metadata']['deduplicated_count']==1
    assert event['metadata']['selected_count']==1 and 'PRIVATE_DATABASE' not in json.dumps(event)


def test_rag_reports_real_search_but_project_skips_general_kb(authenticated_client,caplog):
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    pid=c.post('/api/projects',json={'name':'Synthetic'}).json()['project']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    project=c.post('/api/conversations',json={'title':'Synthetic','projectId':pid}).json()['conversation']['id']
    with SessionLocal() as db:
        db.add(KnowledgeItem(user_id=uid,source_type='manual',title='PRIVATE_TITLE',content='PostgreSQL PRIVATE_DOCUMENT'));db.commit()
        for conv,proj in [(cid,None),(project,pid)]:
            message=Message(conversation_id=conv,role='user',content='PostgreSQL',status='done');db.add(message);db.commit()
            with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=conv,project_id=proj)):
                context.build_chat_context(db,conv,uid,message.content,message,knowledge_search=True)
    result,=events(caplog,'RAG_RETRIEVAL_FINISHED')
    assert result['metadata']['source']=='knowledge' and result['metadata']['selected_count']==1
    assert result['conversation_id']==cid and not any(e['conversation_id']==project for e in events(caplog,'RAG_RETRIEVAL_STARTED'))
    assert 'PRIVATE_' not in json.dumps(events(caplog,'RAG_RETRIEVAL_FINISHED'))


def test_scoped_memory_reports_only_authorized_scopes(authenticated_client,caplog):
    from app.chat.memory import retrieve_relevant_memory
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    pid=c.post('/api/projects',json={'name':'Synthetic'}).json()['project']['id']
    plain=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    project=c.post('/api/conversations',json={'title':'Synthetic','projectId':pid}).json()['conversation']['id']
    with SessionLocal() as db:
        db.add_all([StructuredMemoryItem(user_id=uid,category='preferences',name='language',value='global_en',scope='global'),
            StructuredMemoryItem(user_id=uid,category='preferences',name='language',value='project_fr',scope='project',project_id=pid),
            StructuredMemoryItem(user_id=uid,category='preferences',name='language',value='standalone_de',scope='unassigned')]);db.commit()
        for cid,project_id in [(plain,None),(project,pid)]:
            with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid,project_id=project_id)):
                result=retrieve_relevant_memory(db,uid,'language',conversation_id=cid)
                assert {r.scope for r in result}==({'global','unassigned'} if project_id is None else {'project'})
    plain_event,project_event=events(caplog,'MEMORY_RETRIEVAL_FINISHED')
    assert plain_event['metadata']['global_count']==1 and plain_event['metadata']['unassigned_count']==1
    assert project_event['metadata']['project_count']==1 and project_event['metadata']['overridden_count']==1
    assert project_event['metadata']['global_count']==0


def test_document_rag_is_one_aggregate_pair_not_one_event_per_chunk(authenticated_client,caplog):
    from app.core.models import Attachment,DocumentChunk
    c=authenticated_client;uid=c.get('/api/auth/me').json()['user']['id']
    cid=c.post('/api/conversations',json={'title':'Synthetic'}).json()['conversation']['id']
    with SessionLocal() as db:
        current=Message(conversation_id=cid,role='user',content='PostgreSQL',status='done');db.add(current);db.flush()
        attachment=Attachment(conversation_id=cid,message_id=current.id,name='OPAQUE_FILENAME',content_type='text/plain',size=1,
            storage_path='',extracted_text='OPAQUE_DOCUMENT',extraction_status='ready');db.add(attachment);db.flush()
        db.add_all([DocumentChunk(conversation_id=cid,attachment_id=attachment.id,position=i,content='PostgreSQL OPAQUE_CHUNK') for i in range(10)]);db.commit()
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid)):
            context.build_chat_context(db,cid,uid,current.content,current)
    result,=events(caplog,'RAG_RETRIEVAL_FINISHED')
    assert result['metadata']['source']=='documents' and result['metadata']['candidate_count']==10
    assert result['metadata']['selected_count']==6 and result['metadata']['excluded_count']==4
    assert len(events(caplog,'RAG_RETRIEVAL_STARTED'))==1
    assert 'OPAQUE_' not in json.dumps([result,*events(caplog,'CONTEXT_BUILD_FINISHED')])
