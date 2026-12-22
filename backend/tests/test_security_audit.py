"""Synthetic Security Audit acceptance; no deployment or provider calls."""
import json
from uuid import uuid4
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.core.models import User


def audit():
    from app.core import security_audit
    return security_audit


def test_registration_login_denials_logout_and_privacy(client):
    from app.core.models import SecurityAuditEvent
    name='security-'+uuid4().hex
    register=client.post('/api/auth/register',json={'login':name,'email':name+'@example.invalid','password':'PRIVATE_PASSWORD'})
    assert register.status_code==200
    user=register.json()['user']['id']; client.headers['X-CSRF-Token']=register.json()['csrfToken']
    assert client.post('/api/auth/logout').status_code==200
    client.headers['X-CSRF-Token']=client.get('/api/auth/csrf').json()['csrfToken']
    bad=client.post('/api/auth/login',json={'identifier':name,'password':'WRONG_PRIVATE_PASSWORD'})
    assert bad.status_code==401
    good=client.post('/api/auth/login',json={'identifier':name,'password':'PRIVATE_PASSWORD'})
    assert good.status_code==200
    client.headers['X-CSRF-Token']=good.json()['csrfToken']
    assert client.get('/api/admin/users').status_code==403
    assert client.post('/api/auth/logout',headers={'X-CSRF-Token':'WRONG_PRIVATE_CSRF'}).status_code==403
    with SessionLocal() as db:
        rows=list(db.scalars(select(SecurityAuditEvent)))
        kinds={r.event_type for r in rows}
        assert {'security.account_created','security.authentication','security.session_ended','security.access_denied','security.csrf_rejected'}<=kinds
        created=next(r for r in rows if r.event_type=='security.account_created' and r.subject_user_id==user)
        assert created.actor_user_id is None
        encoded=' '.join(r.envelope for r in rows)
        for private in [name,name+'@example.invalid','PRIVATE_PASSWORD','WRONG_PRIVATE_CSRF']:
            assert private not in encoded
        denied=[r for r in rows if r.event_type=='security.authentication' and r.status=='denied']
        assert denied and all(r.actor_user_id is None and r.subject_user_id is None for r in denied)


def test_registration_and_login_fail_closed_when_mandatory_audit_fails(client, monkeypatch):
    service=audit(); real=service.append_event
    def fail(*args,**kwargs): raise service.SecurityAuditError('audit_unavailable')
    monkeypatch.setattr(service,'append_event',fail)
    name='rollback-'+uuid4().hex
    response=client.post('/api/auth/register',json={'login':name,'email':name+'@example.invalid','password':'synthetic-password'})
    assert response.status_code==503
    assert not any(c.startswith('velorian_session=') for c in response.headers.get_list('set-cookie'))
    with SessionLocal() as db: assert db.scalar(select(User).where(User.login==name)) is None
    monkeypatch.setattr(service,'append_event',real)
    register=client.post('/api/auth/register',json={'login':name,'email':name+'@example.invalid','password':'synthetic-password'})
    assert register.status_code==200
    client.cookies.clear();client.headers['X-CSRF-Token']=client.get('/api/auth/csrf').json()['csrfToken']
    monkeypatch.setattr(service,'append_event',fail)
    response=client.post('/api/auth/login',json={'identifier':name,'password':'synthetic-password'})
    assert response.status_code==503
    assert not any(c.startswith('velorian_session=') for c in response.headers.get_list('set-cookie'))


def test_logout_and_denials_survive_audit_failure(authenticated_client, monkeypatch):
    service=audit()
    monkeypatch.setattr(service,'append_event',lambda *a,**k: (_ for _ in ()).throw(service.SecurityAuditError('unavailable')))
    assert authenticated_client.get('/api/admin/users').status_code==403
    response=authenticated_client.post('/api/auth/logout')
    assert response.status_code==200
    assert any(c.startswith('velorian_session=') and 'Max-Age=0' in c for c in response.headers.get_list('set-cookie'))


def test_purge_anonymizes_and_replay_cannot_restore_identifiers(authenticated_client):
    from app.core.models import SecurityAuditEvent
    from app.operations.user_data import purge_user
    from app.core.event_contracts import serialize_event, parse_event
    service=audit(); uid=authenticated_client.get('/api/auth/me').json()['user']['id']
    event=service.make_event('security.authentication',status='success',actor_type='user',actor_user_id=uid,subject_user_id=uid)
    encoded=serialize_event(event)
    with SessionLocal() as db: service.append_event(db,event);db.commit()
    purge_user(uid,writers_stopped=True,execute=True)
    with SessionLocal() as db:
        row=db.get(SecurityAuditEvent,event.event_id)
        assert row.actor_user_id is None and row.subject_user_id is None and uid not in row.envelope
        assert not service.append_event(db,parse_event(json.loads(encoded)))
        db.commit()
        assert uid not in db.get(SecurityAuditEvent,event.event_id).envelope
        purged=list(db.scalars(select(SecurityAuditEvent).where(SecurityAuditEvent.event_type=='security.account_purged')))
        assert purged and all(uid not in r.envelope for r in purged)
        assert db.get(User,uid) is None

def test_purge_keeps_other_actor_and_rolls_back_on_audit_failure(authenticated_client, monkeypatch):
    from app.core.models import SecurityAuditEvent, RoleChangeAudit
    from app.operations.user_data import purge_user
    from app.core import diagnostic_context as dc
    service=audit(); uid=authenticated_client.get('/api/auth/me').json()['user']['id']; other=str(uuid4())
    with SessionLocal() as db:
        db.add(User(id=other,login='other-'+uuid4().hex,email=other+'@example.invalid',password_hash='synthetic'));db.commit()
    with dc.diagnostic_scope(dc.DiagnosticContext.for_request()):
        event=service.make_event('security.authentication',status='success',actor_type='user',actor_user_id=other,subject_user_id=uid)
    with SessionLocal() as db:
        service.require_event(db,event)
        db.add(RoleChangeAudit(actor_user_id=other,target_user_id=uid,old_role='user',new_role='admin',
            **service.role_links(other,uid,'user','admin')));db.commit()
    original=service.require_event
    monkeypatch.setattr(service,'require_event',lambda *a,**k: (_ for _ in ()).throw(service.SecurityAuditError()))
    with pytest.raises(service.SecurityAuditError):purge_user(uid,writers_stopped=True,execute=True)
    with SessionLocal() as db:
        assert db.get(User,uid) is not None
        assert db.get(SecurityAuditEvent,event.event_id).subject_user_id==uid
    monkeypatch.setattr(service,'require_event',original)
    purge_user(uid,writers_stopped=True,execute=True)
    with SessionLocal() as db:
        row=db.get(SecurityAuditEvent,event.event_id)
        assert row.actor_user_id==other and row.subject_user_id is None
        assert other in row.envelope and uid not in row.envelope
        assert row.diagnostic_correlation_id is None and row.request_id is None and row.instance_id is None
        role=db.scalar(select(RoleChangeAudit).where(RoleChangeAudit.actor_user_id==other))
        assert role.target_user_id!=uid and role.diagnostic_correlation_id is None and role.request_id is None


def test_append_only_and_invalid_stale_identity(authenticated_client):
    from sqlalchemy import update
    from app.core.models import SecurityAuditEvent
    service=audit()
    event=service.make_event('security.csrf_rejected',status='denied',error_code='CSRF_INVALID')
    with SessionLocal() as db:service.require_event(db,event);db.commit()
    with SessionLocal() as db:
        db.get(SecurityAuditEvent,event.event_id).status='success'
        with pytest.raises(service.SecurityAuditError):db.commit()
        db.rollback()
        with pytest.raises(service.SecurityAuditError):db.execute(update(SecurityAuditEvent).values(status='success'))
    stale=service.make_event('security.authentication',status='success',actor_type='user',actor_user_id=str(uuid4()))
    with SessionLocal() as db:
        with pytest.raises(service.SecurityAuditError):service.require_event(db,stale)


def test_bootstrap_and_cli_creation_roll_back_on_audit_failure(client, monkeypatch):
    from app.admin import admin_cli
    service=audit(); name='cli-rollback-'+uuid4().hex
    monkeypatch.setattr(admin_cli.getpass,'getpass',lambda _: 'synthetic-password')
    monkeypatch.setattr(service,'append_event',lambda *a,**k: (_ for _ in ()).throw(service.SecurityAuditError()))
    assert admin_cli.main(['create-user','--login',name,'--email',name+'@example.invalid'])==1
    with SessionLocal() as db:
        assert db.scalar(select(User.id).where(User.login==name)) is None
        user=User(login=name,email=name+'@example.invalid',password_hash='synthetic');db.add(user);db.commit();uid=user.id
    with pytest.raises(service.SecurityAuditError): admin_cli.bootstrap_owner(uid)
    with SessionLocal() as db:assert db.get(User,uid).role=='user'


def test_mass_denials_are_bounded_and_cancelled_work_keeps_its_slot(monkeypatch):
    import asyncio
    from threading import Event, Lock, BoundedSemaphore
    service=audit(); entered=Event(); release=Event(); lock=Lock(); active=[]
    monkeypatch.setattr(service,'DENIAL_SLOTS',BoundedSemaphore(2))
    def blocked(event):
        with lock:
            active.append(event)
            if len(active)==2:entered.set()
        assert release.wait(5)
        return True
    monkeypatch.setattr(service,'_detached',blocked)
    async def run():
        first=asyncio.create_task(service.denial('security.access_denied',error_code='AUTH_REQUIRED'))
        second=asyncio.create_task(service.denial('security.access_denied',error_code='AUTH_REQUIRED'))
        try:
            assert await asyncio.to_thread(entered.wait,2)
            results=await asyncio.gather(*(service.denial('security.access_denied',error_code='AUTH_REQUIRED') for _ in range(1000)))
            assert results==[False]*1000 and len(active)==2
            first.cancel();await asyncio.sleep(0);first.cancel();await asyncio.sleep(0)
            assert not first.done()
            assert not await service.denial('security.access_denied',error_code='AUTH_REQUIRED')
        finally:
            release.set()
            results=await asyncio.gather(first,second,return_exceptions=True)
        assert isinstance(results[0],asyncio.CancelledError) and results[1] is True
        assert service.DENIAL_SLOTS.acquire(False) and service.DENIAL_SLOTS.acquire(False)
        assert not service.DENIAL_SLOTS.acquire(False)
        service.DENIAL_SLOTS.release();service.DENIAL_SLOTS.release()
    asyncio.run(run())


def test_context_isolated_and_failure_does_not_log_stale_identity(monkeypatch):
    import asyncio
    from app.core import diagnostic_context as dc, observability
    service=audit(); contexts=[dc.DiagnosticContext.for_request() for _ in range(2)]; events=[]; errors=[]
    monkeypatch.setattr(service,'_detached',lambda event: events.append(event) or True)
    async def operation(root):
        with dc.diagnostic_scope(root):
            await service.denial('security.access_denied',error_code='AUTH_REQUIRED')
    async def run():await asyncio.gather(*(operation(root) for root in contexts))
    asyncio.run(run())
    assert {(e.correlation_id,e.request_id) for e in events}=={(c.correlation_id,c.request_id) for c in contexts}
    monkeypatch.setattr(observability,'log_technical_event',lambda *a,**k: errors.append((dc.capture_context(),a,k)))
    with dc.diagnostic_scope(contexts[0]):service.failed('conflict')
    assert errors and errors[0][0] is None
    assert contexts[0].correlation_id not in str(errors)


def test_mandatory_auth_audit_survives_saturated_noncritical_sinks(client, monkeypatch):
    from app.core.models import SecurityAuditEvent
    from app.core.telemetry_writer import BoundedWriter
    monkeypatch.setattr(BoundedWriter,'submit',lambda *a,**k: False)
    name='saturated-'+uuid4().hex
    registered=client.post('/api/auth/register',json={'login':name,'email':name+'@example.invalid','password':'synthetic-password'})
    assert registered.status_code==200
    uid=registered.json()['user']['id'];client.cookies.clear()
    client.headers['X-CSRF-Token']=client.get('/api/auth/csrf').json()['csrfToken']
    assert client.post('/api/auth/login',json={'identifier':name,'password':'synthetic-password'}).status_code==200
    with SessionLocal() as db:
        kinds=set(db.scalars(select(SecurityAuditEvent.event_type).where(SecurityAuditEvent.subject_user_id==uid)))
        assert {'security.account_created','security.authentication'}<=kinds


def test_denial_and_logout_do_not_expose_audit_connection_failure(authenticated_client,monkeypatch,caplog):
    service=audit()
    def unavailable():raise OSError('PRIVATE_DATABASE_CREDENTIALS_CANARY')
    monkeypatch.setattr(service,'SessionLocal',unavailable)
    denied=authenticated_client.get('/api/admin/users')
    assert denied.status_code==403 and denied.json()['error']['code']=='INSUFFICIENT_ROLE'
    logout=authenticated_client.post('/api/auth/logout')
    assert logout.status_code==200
    assert any('Max-Age=0' in c for c in logout.headers.get_list('set-cookie'))
    assert 'PRIVATE_DATABASE_CREDENTIALS_CANARY' not in denied.text+logout.text+caplog.text


def test_logout_clears_cookies_if_optional_identity_lookup_and_rollback_fail(monkeypatch,caplog):
    from fastapi import Request, Response
    from types import SimpleNamespace
    from app.auth import auth_routes
    def unavailable(*a,**k):raise OSError('PRIVATE_DATABASE_CREDENTIALS_CANARY')
    monkeypatch.setattr(auth_routes,'get_current_user',unavailable)
    monkeypatch.setattr(audit(),'best_effort_outcome',lambda _:False)
    request=Request({'type':'http','headers':[(b'cookie',b'velorian_session=synthetic')]})
    response=Response()
    assert auth_routes.logout(request,response,SimpleNamespace(rollback=unavailable))=={'ok':True}
    assert len([c for c in response.headers.getlist('set-cookie') if 'Max-Age=0' in c])==2
    assert 'PRIVATE_DATABASE_CREDENTIALS_CANARY' not in caplog.text
