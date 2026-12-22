"""Activity ownership, immutable replay and late delivery after offline purge."""
import json
from uuid import uuid4
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from app.core.database import Base
from app.core.models import ActivityEvent, User
from app.core.activity_telemetry import activity_snapshot, persist_activity_batch
from app.core import diagnostic_context as dc
from test_diagnostic_storage import store


def test_snapshot_has_actor_subject_confirmed_scope_and_immutable_ids(store):
    Base.metadata.create_all(store);factory=sessionmaker(store)
    uid,cid,pid,rid=[str(uuid4()) for _ in range(4)]
    with factory() as db:
        db.add(User(id=uid,login='scope',email='scope@example.invalid',password_hash='synthetic'));db.commit()
    root=dc.DiagnosticContext.for_request()
    with dc.diagnostic_scope(root):
        snapshot=activity_snapshot(user_id=uid,event_type='conversation.created',resource_type='conversation',resource_id=cid,
            conversation_id=cid,project_id=pid,generation_run_id=rid)
    event=json.loads(snapshot)['diagnostic']
    assert (event['actor_user_id'],event['subject_user_id'],event['actor_type'])==(uid,uid,'user')
    assert (event['conversation_id'],event['project_id'],event['generation_run_id'])==(cid,pid,rid)
    assert (event['correlation_id'],event['request_id'])==(root.correlation_id,root.request_id)
    assert persist_activity_batch([snapshot],factory)==1
    assert persist_activity_batch([snapshot],factory)==0
    changed=json.loads(snapshot);changed['row']['resource_type']='project'
    assert persist_activity_batch([json.dumps(changed)],factory)==0
    with factory() as db:
        row=db.get(ActivityEvent,event['event_id'])
        assert row.resource_type=='conversation' and json.loads(row.diagnostic_envelope)==event


def test_activity_refuses_cross_user_context_and_projection(store):
    from dataclasses import replace
    from app.core.event_contracts import EventValidationError
    uid,other=str(uuid4()),str(uuid4())
    with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=other,conversation_id=str(uuid4()))):
        with pytest.raises(EventValidationError):activity_snapshot(user_id=uid,event_type='conversation.created',resource_type='conversation')
    Base.metadata.create_all(store);factory=sessionmaker(store)
    with factory() as db:
        db.add(User(id=uid,login='subject',email='subject@example.invalid',password_hash='synthetic'));db.commit()
    snapshot=json.loads(activity_snapshot(user_id=uid,event_type='conversation.created',resource_type='conversation'))
    snapshot['diagnostic']['actor_user_id']=other
    assert persist_activity_batch([json.dumps(snapshot)],factory)==0


def test_purge_and_late_delivery_cannot_restore_activity_identifiers(store,monkeypatch):
    from app.operations import user_data
    Base.metadata.create_all(store);factory=sessionmaker(store)
    monkeypatch.setattr(user_data,'SessionLocal',factory)
    uid,other=str(uuid4()),str(uuid4())
    with factory() as db:
        db.add_all([User(id=uid,login='erase',email='erase@example.invalid',password_hash='synthetic'),
            User(id=other,login='retain',email='retain@example.invalid',password_hash='synthetic')]);db.commit()
    old=activity_snapshot(user_id=uid,event_type='auth.login',resource_type='user',resource_id=uid)
    retained=activity_snapshot(user_id=other,event_type='auth.login',resource_type='user',resource_id=other)
    assert persist_activity_batch([old,retained],factory)==2
    delayed=activity_snapshot(user_id=uid,event_type='auth.logout',resource_type='user',resource_id=uid)
    user_data.purge_user(uid,writers_stopped=True,execute=True)
    assert persist_activity_batch([old,delayed,retained],factory)==0
    with factory() as db:
        events=list(db.scalars(select(ActivityEvent)))
        assert len(events)==1 and events[0].user_id==other
        assert uid not in events[0].diagnostic_envelope


def test_concurrent_owned_delivery_keeps_single_original_event(store):
    from concurrent.futures import ThreadPoolExecutor
    Base.metadata.create_all(store);factory=sessionmaker(store)
    uid=str(uuid4())
    with factory() as db:
        db.add(User(id=uid,login='concurrent',email='concurrent@example.invalid',password_hash='synthetic'));db.commit()
    snapshot=activity_snapshot(user_id=uid,event_type='auth.login',resource_type='user',resource_id=uid)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _:persist_activity_batch([snapshot],factory),range(4)))==1
    with factory() as db:
        rows=list(db.scalars(select(ActivityEvent)))
        assert len(rows)==1 and rows[0].id==json.loads(snapshot)['row']['id']


def test_purge_failure_rolls_back_activity_deletion(store,monkeypatch):
    from app.operations import user_data
    from app.core import security_audit
    Base.metadata.create_all(store);factory=sessionmaker(store)
    monkeypatch.setattr(user_data,'SessionLocal',factory);uid=str(uuid4())
    with factory() as db:
        db.add(User(id=uid,login='rollback',email='rollback@example.invalid',password_hash='synthetic'));db.commit()
    snapshot=activity_snapshot(user_id=uid,event_type='auth.login',resource_type='user',resource_id=uid)
    assert persist_activity_batch([snapshot],factory)==1
    def fail(*a,**k):raise security_audit.SecurityAuditError()
    monkeypatch.setattr(security_audit,'require_event',fail)
    with pytest.raises(security_audit.SecurityAuditError):user_data.purge_user(uid,writers_stopped=True,execute=True)
    with factory() as db:
        assert db.get(User,uid) is not None
        assert db.get(ActivityEvent,json.loads(snapshot)['row']['id']).user_id==uid


@pytest.mark.parametrize('fault',['transient','unknown_commit'])
def test_missing_identity_is_counted_once_across_retry_or_commit_failure(store,monkeypatch,fault):
    import sqlite3
    from sqlalchemy.exc import OperationalError
    from prometheus_client import CollectorRegistry
    from app.core import activity_telemetry as activity
    from app.core.telemetry_metrics import WriterMetrics
    from app.core.telemetry_writer import WriteFailure
    Base.metadata.create_all(store);factory=sessionmaker(store);metrics=WriterMetrics(CollectorRegistry())
    monkeypatch.setattr(activity,'METRICS',metrics)
    good=activity_snapshot(user_id=None,event_type='auth.login',resource_type='user')
    missing=activity_snapshot(user_id=str(uuid4()),event_type='auth.login',resource_type='user')
    attempts=[]
    class Faulty:
        def __init__(self):self.db=factory()
        def __enter__(self):return self
        def __exit__(self,*_):self.db.close()
        def __getattr__(self,key):return getattr(self.db,key)
        def execute(self,*a,**k):
            if fault=='transient' and not attempts:
                attempts.append(True);error=sqlite3.OperationalError('synthetic busy');error.sqlite_errorcode=sqlite3.SQLITE_BUSY
                raise OperationalError('synthetic',{},error)
            return self.db.execute(*a,**k)
        def commit(self):
            self.db.commit()
            if fault=='unknown_commit':raise OSError('synthetic acknowledgement')
    if fault=='transient':assert persist_activity_batch([missing,good],Faulty)==1
    else:
        with pytest.raises(WriteFailure) as failure:persist_activity_batch([missing,good],Faulty)
        assert failure.value.reason=='unknown_commit' and failure.value.failed==1
    assert metrics.dropped.labels('sql','invalid')._value.get()==1


def test_postgresql_delivery_protects_identity_without_blocking_role_update(store):
    if store.dialect.name!='postgresql':pytest.skip('PostgreSQL row-lock compatibility')
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy import event, update, delete, text
    from sqlalchemy.exc import OperationalError
    Base.metadata.create_all(store);factory=sessionmaker(store);uid=str(uuid4())
    with factory() as db:
        db.add(User(id=uid,login='lock',email='lock@example.invalid',password_hash='synthetic'));db.commit()
    snapshot=activity_snapshot(user_id=uid,event_type='auth.login',resource_type='user',resource_id=uid)
    entered,release=Event(),Event()
    def gate(_connection,_cursor,_statement,_parameters,context,_many):
        statement=getattr(context.compiled,'statement',None)
        if getattr(statement,'is_insert',False) and statement.table.name=='activity_events':
            entered.set();assert release.wait(3)
    event.listen(store,'before_cursor_execute',gate)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending=pool.submit(persist_activity_batch,[snapshot],factory)
            try:
                assert entered.wait(1)
                with factory() as db:
                    db.execute(text("SET LOCAL lock_timeout='200ms'"))
                    db.execute(update(User).where(User.id==uid).values(role='admin'));db.commit()
                with pytest.raises(OperationalError):
                    with factory() as db:
                        db.execute(text("SET LOCAL lock_timeout='200ms'"))
                        db.execute(delete(User).where(User.id==uid));db.commit()
            finally:release.set()
            assert pending.result(2)==1
    finally:event.remove(store,'before_cursor_execute',gate)
    with factory() as db:assert db.get(User,uid).role=='admin'
