"""Observe unchanged commit/freshness receipts on SQLite and disposable PostgreSQL."""
import asyncio
from dataclasses import replace
from datetime import datetime,timedelta,timezone
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from app.core.database import Base
from app.core.models import User,Conversation,Project,StructuredMemoryItem,MemoryExtractionRun
from app.core import diagnostic_context as dc
from app.chat.memory import validate_memory_patch
from app.generation import generation_worker as worker
from app.providers import chat_providers
from test_memory_provenance import make_source
from test_context_diagnostics import events
from test_diagnostic_storage import store


@pytest.mark.parametrize('project',[False,True])
def test_committed_patch_freshness_and_dispatch_receipt_diagnostics(store,monkeypatch,caplog,project):
    Base.metadata.create_all(store)
    from app.core.migrations import run_migrations
    with store.begin() as connection:run_migrations(connection)
    factory=sessionmaker(store,expire_on_commit=False);monkeypatch.setattr(worker,'SessionLocal',factory)
    monkeypatch.setattr(chat_providers,'client',object())
    with factory() as db:
        user=User(login='storage',email='storage@example.invalid',password_hash='synthetic');db.add(user);db.flush();uid=user.id
        item=Project(user_id=uid,name='Synthetic') if project else None
        if item:db.add(item);db.flush()
        conversation=Conversation(user_id=uid,title='Synthetic',project_id=item.id if item else None);db.add(conversation);db.flush();cid=conversation.id
        newer=make_source(db,uid,datetime.now(timezone.utc),conversation_id=cid)
        older=make_source(db,uid,datetime.now(timezone.utc)-timedelta(days=1),conversation_id=cid);db.commit()
    dispatched=[]
    async def patch(text,**_):
        dispatched.append(text)
        return validate_memory_patch({'project':{},'preferences':{'language':text},'decisions':[]})
    monkeypatch.setattr(worker,'_extract_memory_patch',patch)
    async def run():
        for source,text in [(newer,'Запомни newer'),(newer,'Запомни duplicate'),(older,'Запомни older')]:
            root=replace(dc.DiagnosticContext.for_request(),user_id=uid,conversation_id=cid,project_id=source.project_id,generation_run_id=source.generation_run_id)
            with dc.diagnostic_scope(root):
                await worker._extract_and_store_memory(uid,text,conversation_id=cid,
                    source_generation_run_id=source.generation_run_id,expected_source=source)
    asyncio.run(run())
    assert dispatched==['Запомни newer','Запомни older']
    with factory() as db:
        memory=db.scalar(select(StructuredMemoryItem))
        assert memory.value=='Запомни newer' and memory.scope==('project' if project else 'unassigned')
        assert {row.status for row in db.scalars(select(MemoryExtractionRun))}=={'completed'}
    first,stale=events(caplog,'MEMORY_PATCH_SAVED')
    if first['metadata'].get('unknown_write_count'):
        assert first['metadata']['unknown_write_count']==1 and 'applied_count' not in first['metadata']
    else:assert first['metadata']['applied_count']==1
    assert stale['metadata']['stale_count']==1
    assert stale['metadata']['applied_count']==0
