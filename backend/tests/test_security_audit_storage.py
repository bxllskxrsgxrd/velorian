"""Same migration/atomicity/replay invariants on SQLite and disposable PostgreSQL schemas."""
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import pytest
from sqlalchemy import select, text, inspect
from sqlalchemy.orm import sessionmaker
from app.core.database import Base
from app.core.models import User, SecurityAuditEvent, RoleChangeAudit
from app.core import security_audit as service
from test_diagnostic_storage import store


def test_fresh_migration_and_partial_index_recovery(store):
    from app.core.migrations import run_migrations, MIGRATIONS
    Base.metadata.create_all(store)
    with store.begin() as c:
        run_migrations(c);run_migrations(c)
        assert c.scalar(text('SELECT count(*) FROM schema_migrations'))==len(MIGRATIONS)
        c.execute(text('DROP INDEX ix_security_root_created'))
    from app.core.security_migration import migrate_security
    with store.begin() as c:migrate_security(c)
    assert 'ix_security_root_created' in {i['name'] for i in inspect(store).get_indexes('security_audit_events')}


def test_history_partial_ddl_and_incompatible_schema(store):
    from app.core.security_migration import migrate_security
    Base.metadata.create_all(store)
    with store.begin() as c:
        c.execute(text('DROP TABLE role_change_audits'))
        c.execute(text('CREATE TABLE role_change_audits (id VARCHAR(36) PRIMARY KEY, actor_user_id VARCHAR(36), target_user_id VARCHAR(36), old_role VARCHAR(16), new_role VARCHAR(16), created_at TIMESTAMP, correlation_id VARCHAR(128))'))
        c.execute(text("INSERT INTO role_change_audits VALUES (:id,:actor,:target,'user','admin',CURRENT_TIMESTAMP,'historical')"),{'id':str(uuid4()),'actor':str(uuid4()),'target':str(uuid4())})
        c.execute(text('ALTER TABLE role_change_audits ADD COLUMN request_id VARCHAR(36) CONSTRAINT ck_role_change_audits_request_id CHECK (request_id IS NULL OR length(request_id)=36)'))
        before=c.execute(text('SELECT id,actor_user_id,target_user_id,old_role,new_role FROM role_change_audits')).one()
        migrate_security(c);migrate_security(c)
        after=c.execute(text('SELECT id,actor_user_id,target_user_id,old_role,new_role FROM role_change_audits')).one()
        assert before==after
        assert c.scalar(text('SELECT diagnostic_correlation_id FROM role_change_audits')) is None
        c.execute(text('DROP INDEX ix_security_root_created'))
        c.execute(text('CREATE UNIQUE INDEX ix_security_root_created ON security_audit_events (request_id)'))
    with pytest.raises(RuntimeError):
        with store.begin() as c:migrate_security(c)


def test_replay_conflict_and_ambiguous_commit(store, monkeypatch):
    Base.metadata.create_all(store);factory=sessionmaker(store)
    event=service.make_event('security.csrf_rejected',status='denied',error_code='CSRF_INVALID')
    def write(_):
        with factory() as db:
            inserted=service.append_event(db,event);db.commit();return inserted
    with ThreadPoolExecutor(max_workers=4) as pool: assert sum(pool.map(write,range(4)))==1
    modified=json.loads(__import__('app.core.event_contracts',fromlist=['serialize_event']).serialize_event(event));modified['metadata']['source']='cli'
    from app.core.event_contracts import parse_event,serialize_event
    with factory() as db:
        assert not service.append_event(db,parse_event(modified));db.commit()
        assert db.get(SecurityAuditEvent,event.event_id).envelope==serialize_event(event)
    new=service.make_event('security.access_denied',status='denied',error_code='AUTH_REQUIRED')
    with factory() as db:
        service.require_event(db,new)
        def uncertain_commit():
            db.commit()
            raise OSError('synthetic lost acknowledgement')
        with pytest.raises(OSError): uncertain_commit()
    with factory() as db:
        assert not service.append_event(db,new);db.commit()
        assert len(list(db.scalars(select(SecurityAuditEvent).where(SecurityAuditEvent.id==new.event_id))))==1


def test_bootstrap_purge_rollback_anonymization_and_stale_replay(store,monkeypatch):
    Base.metadata.create_all(store);factory=sessionmaker(store,expire_on_commit=False)
    from app.admin import admin_cli
    from app.operations import user_data
    monkeypatch.setattr(user_data,'SessionLocal',factory)
    with factory() as db:
        user=User(login='target',email='target@example.invalid',password_hash='synthetic')
        other=User(login='other',email='other@example.invalid',password_hash='synthetic')
        db.add_all([user,other]);db.commit();uid=user.id;other_id=other.id
    original=service.require_event
    def fail(*a,**k):raise service.SecurityAuditError()
    monkeypatch.setattr(service,'require_event',fail)
    with pytest.raises(service.SecurityAuditError):admin_cli.bootstrap_owner(uid,store)
    with factory() as db:assert db.get(User,uid).role=='user'
    monkeypatch.setattr(service,'require_event',original)
    admin_cli.bootstrap_owner(other_id,store)
    event=service.make_event('security.authentication',status='success',actor_type='user',actor_user_id=other_id,subject_user_id=uid)
    with factory() as db:
        service.require_event(db,event);db.commit()
        from app.core.models import AIUsageEvent, AIBudgetDay, AIBudgetReservation
        from decimal import Decimal
        usage=AIUsageEvent(user_id=uid,purpose='chat',task_type='chat',provider='groq',model='synthetic',
            prompt_version='chat:v1',status='success',latency_ms=1,estimated_cost_usd=Decimal('0.00000001'))
        db.add(usage);db.flush();usage_id=usage.id
        db.add(AIBudgetDay(day='2026-12-24',subject=uid,spent_units=1,reserved_units=20))
        db.add(AIBudgetReservation(key='synthetic',day='2026-12-24',user_id=uid,provider='groq',model='synthetic',reserved_units=20,state='unknown'))
        db.commit()
    monkeypatch.setattr(service,'require_event',fail)
    with pytest.raises(service.SecurityAuditError):user_data.purge_user(uid,writers_stopped=True,execute=True)
    with factory() as db:
        assert db.get(User,uid) is not None and db.get(SecurityAuditEvent,event.event_id).subject_user_id==uid
    monkeypatch.setattr(service,'require_event',original)
    user_data.purge_user(uid,writers_stopped=True,execute=True)
    with factory() as db:
        row=db.get(SecurityAuditEvent,event.event_id)
        assert row.actor_user_id==other_id and row.subject_user_id is None and uid not in row.envelope
        assert not service.append_event(db,event);db.commit()
        assert uid not in db.get(SecurityAuditEvent,event.event_id).envelope
        assert db.get(User,uid) is None
        assert db.get(AIUsageEvent,usage_id).estimated_cost_usd==Decimal('0.00000001')
        day=db.get(AIBudgetDay,('2026-12-24',uid));reservation=db.get(AIBudgetReservation,'synthetic')
        assert (day.spent_units,day.reserved_units,reservation.reserved_units,reservation.state)==(1,20,20,'unknown')
        purged=list(db.scalars(select(SecurityAuditEvent).where(SecurityAuditEvent.event_type=='security.account_purged')))
        assert purged and all(uid not in row.envelope for row in purged)


def test_utf8_byte_limit_and_failed_migration_marker(store):
    from sqlalchemy.exc import IntegrityError
    from app.core.migrations import MIGRATIONS, SCHEMA_MIGRATIONS, run_migrations
    from datetime import datetime, timezone
    Base.metadata.create_all(store)
    values=service._values(service.make_event('security.csrf_rejected',status='denied',error_code='CSRF_INVALID'))
    values['envelope']='я'*4097
    with pytest.raises(IntegrityError):
        with store.begin() as c:c.execute(SecurityAuditEvent.__table__.insert().values(values))
    with store.begin() as c:
        SCHEMA_MIGRATIONS.create(c)
        # Exercise LOG.2.2 itself even when later migrations have been appended.
        position = next(i for i, (version, _) in enumerate(MIGRATIONS) if version == '20261224_02_security_audit')
        preceding = MIGRATIONS[:position]
        for version,_ in preceding:
            c.execute(SCHEMA_MIGRATIONS.insert().values(version=version,applied_at=datetime.now(timezone.utc)))
        c.execute(text('DROP INDEX ix_security_root_created'))
        c.execute(text('CREATE UNIQUE INDEX ix_security_root_created ON security_audit_events (request_id)'))
    with pytest.raises(RuntimeError):
        with store.begin() as c:run_migrations(c)
    with store.connect() as c:assert c.scalar(text('SELECT count(*) FROM schema_migrations'))==len(preceding)


def test_http_critical_transactions_and_canonical_role_audit(store,monkeypatch):
    from fastapi import Request, Response
    from sqlalchemy import event as sql_event
    from sqlalchemy.orm import Session
    from app.auth import auth_routes as auth
    from app.admin import admin_users
    from app.core import diagnostic_context as dc
    Base.metadata.create_all(store);factory=sessionmaker(store,expire_on_commit=False)
    monkeypatch.setattr(auth,'record_activity_event',lambda **k:False)
    monkeypatch.setattr(admin_users,'record_activity_event',lambda **k:False)
    request=Request({'type':'http','method':'POST','scheme':'http','path':'/api/auth/login','headers':[],
        'query_string':b'','client':('127.0.0.1',1),'server':('test',80)})
    request.state.request_id=str(uuid4());password='synthetic-password'
    payload=auth.RegisterPayload(login='transaction',email='transaction@example.invalid',password=password)
    original=service.require_event
    def fail(*a,**k):raise service.SecurityAuditError()
    monkeypatch.setattr(service,'require_event',fail)
    response=Response()
    with factory() as db:
        with pytest.raises(service.SecurityAuditError):auth.register(payload,request,response,db)
        assert db.scalar(select(User.id)) is None and not response.headers.get('set-cookie')
    monkeypatch.setattr(service,'require_event',original)
    with factory() as db:uid=auth.register(payload,request,Response(),db)['user']['id']
    monkeypatch.setattr(service,'require_event',fail);response=Response()
    with factory() as db:
        with pytest.raises(service.SecurityAuditError):auth.login(auth.LoginPayload(identifier='transaction',password=password),request,response,db)
        assert not response.headers.get('set-cookie')
    monkeypatch.setattr(service,'require_event',original)
    with factory() as db:
        auth.login(auth.LoginPayload(identifier='transaction',password=password),request,Response(),db)
        owner=User(login='owner',email='owner@example.invalid',password_hash='synthetic',role='owner')
        db.add(owner);db.commit();oid=owner.id
    def reject_role(session,*_):
        if any(isinstance(row,RoleChangeAudit) for row in session.new):raise RuntimeError('synthetic audit rejection')
    sql_event.listen(Session,'before_flush',reject_role)
    try:
        with factory() as db:
            with pytest.raises(RuntimeError):admin_users.update_admin_user_role(uid,admin_users.RoleUpdatePayload(role='admin'),request,db.get(User,oid),db)
            assert db.get(User,uid).role=='user' and not list(db.scalars(select(RoleChangeAudit)))
    finally:sql_event.remove(Session,'before_flush',reject_role)
    root=dc.DiagnosticContext.for_request()
    with factory() as db, dc.diagnostic_scope(root):
        assert admin_users.update_admin_user_role(uid,admin_users.RoleUpdatePayload(role='admin'),request,db.get(User,oid),db)['changed']
    with factory() as db:
        roles=list(db.scalars(select(RoleChangeAudit)))
        assert len(roles)==1 and roles[0].diagnostic_correlation_id==root.correlation_id
        assert roles[0].diagnostic_schema_version==1 and roles[0].request_id==root.request_id
        assert set(db.scalars(select(SecurityAuditEvent.event_type)))=={'security.account_created','security.authentication'}


def test_cli_creation_atomicity_on_store(store,monkeypatch):
    from app.admin import admin_cli
    Base.metadata.create_all(store);factory=sessionmaker(store)
    monkeypatch.setattr(admin_cli,'engine',store)
    monkeypatch.setattr(admin_cli,'init_database',lambda:None)
    monkeypatch.setattr(admin_cli.getpass,'getpass',lambda _:'synthetic-password')
    original=service.require_event
    def fail(*a,**k):raise service.SecurityAuditError()
    monkeypatch.setattr(service,'require_event',fail)
    args=['create-user','--login','cli-atomic','--email','cli-atomic@example.invalid']
    assert admin_cli.main(args)==1
    with factory() as db:assert db.scalar(select(User.id)) is None
    monkeypatch.setattr(service,'require_event',original)
    assert admin_cli.main(args)==0
    with factory() as db:
        user=db.scalar(select(User));row=db.scalar(select(SecurityAuditEvent))
        assert row.subject_user_id==user.id and row.actor_type=='operator'
        assert json.loads(row.envelope)['metadata']=={'source':'cli'}


def test_independent_denial_commit_survives_request_rollback(store,monkeypatch):
    Base.metadata.create_all(store);factory=sessionmaker(store)
    monkeypatch.setattr(service,'SessionLocal',factory)
    event=service.make_event('security.access_denied',status='denied',error_code='AUTH_REQUIRED')
    with factory() as request_db:
        request_db.add(User(login='rolled-back',email='rolled-back@example.invalid',password_hash='synthetic'))
        assert service.best_effort_outcome(event)
        request_db.rollback()
    with factory() as db:
        assert db.get(SecurityAuditEvent,event.event_id) is not None
        assert db.scalar(select(User.id)) is None


def test_denial_lock_timeout_does_not_poison_next_transaction(store,monkeypatch):
    Base.metadata.create_all(store);factory=sessionmaker(store,expire_on_commit=False)
    monkeypatch.setattr(service,'SessionLocal',factory)
    with factory() as db:
        user=User(login='locked',email='locked@example.invalid',password_hash='synthetic');db.add(user);db.commit();uid=user.id
    event=service.make_event('security.access_denied',status='denied',actor_type='user',actor_user_id=uid,error_code='INSUFFICIENT_ROLE')
    with factory() as locked:
        user=locked.scalar(select(User).where(User.id==uid).with_for_update());user.login='held';locked.flush()
        assert not service.best_effort_outcome(event)
        locked.rollback()
    assert service.best_effort_outcome(event)
    with factory() as db:assert db.get(SecurityAuditEvent,event.event_id).actor_user_id==uid
