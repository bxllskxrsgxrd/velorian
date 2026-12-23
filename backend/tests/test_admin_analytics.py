from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.auth import profile
from app.core.database import SessionLocal
from app.core.models import AIUsageEvent, ActivityEvent
from app.auth.roles import UserRole
from test_profile import _create_identity, _set_session, _usage_event

PATHS = ['/api/admin/usage', '/api/admin/usage/users', '/api/admin/usage/events', '/api/admin/activity']


@pytest.mark.parametrize('role', [None, UserRole.USER, UserRole.ADMIN, UserRole.OWNER])
def test_analytics_permissions_and_revocation(client, role):
    if role:
        uid, _ = _create_identity('analytics-role', role)
        _set_session(client, uid)
    for path in PATHS:
        assert client.get(path).status_code == (401 if role is None else 403 if role == UserRole.USER else 200)
    if role == UserRole.ADMIN:
        from app.core.models import User
        with SessionLocal() as db:
            db.get(User, uid).role = UserRole.USER
            db.commit()
        for path in PATHS:
            assert client.get(path).status_code == 403
    if role == UserRole.OWNER:
        from app.core.models import User
        with SessionLocal() as db:
            db.get(User, uid).role = UserRole.USER
            db.commit()


def test_analytics_scopes_nulls_pagination_filters_and_read_only(client, monkeypatch):
    admin, _ = _create_identity('analytics-admin', UserRole.ADMIN)
    uid, cid = _create_identity('analytics-target')
    empty, _ = _create_identity('analytics-empty')
    now = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(profile, 'utc_now', lambda: now)
    boundary = now - timedelta(days=7)
    with SessionLocal() as db:
        for ident, user, cost, tokens, date, provider, status in [
            ('analytics-a', uid, Decimal('0.1'), 10, boundary, 'groq', 'success'),
            ('analytics-b', uid, None, None, boundary, 'groq', 'error'),
            ('analytics-c', None, Decimal('0.2'), 20, now, 'gemini', 'cancelled'),
            ('analytics-old', uid, Decimal('9'), 900, boundary - timedelta(microseconds=1), 'old', 'success'),
        ]:
            event = _usage_event(id=ident, user_id=user, conversation_id=None, purpose='chat', provider=provider,
                model='m', status=status, created_at=date, input_tokens=tokens, output_tokens=tokens,
                cached_tokens=tokens, cost=cost)
            event.correlation_id = 'same-attempts-private'
            db.add(event)
        db.add_all([ActivityEvent(id=f'analytics-{i}', user_id=user, event_type='analytics.test',
            resource_type='user', resource_id='private-resource', correlation_id='private-correlation',
            status='success', created_at=boundary) for i, user in enumerate([uid, None])])
        db.commit()
        before = {cls: [tuple(row) for row in db.execute(select(cls.__table__).order_by(cls.id))]
                  for cls in (AIUsageEvent, ActivityEvent)}
    _set_session(client, admin)
    params = {'period': '7d', 'purpose': 'chat'}
    result = client.get(PATHS[0], params=params).json()
    assert result['from'] == boundary.isoformat()
    assert result['totals'] == dict(requestCount=3, successCount=1, errorCount=1, cancelledCount=1,
        inputTokens=30, outputTokens=30, cachedTokens=30, totalTokens=60,
        knownCostUsd='0.30000000', unknownCostCount=1, unknownTokenCount=1)
    assert sum(x['requestCount'] for x in result['models']) == 3
    assert client.get(PATHS[0]).json()['period'] == '30d'
    assert client.get(PATHS[0], params={'period':'all','userId':uid}).json()['totals']['requestCount'] == 3
    assert client.get(PATHS[0], params={'period':'90d','userId':uid}).json()['totals']['requestCount'] == 3
    all_users = client.get(PATHS[1], params=dict(params,pageSize=1)).json()
    next_users = client.get(PATHS[1], params=dict(params,pageSize=1,page=2)).json()
    assert all_users['total'] == next_users['total'] == 2
    assert all_users['users'][0]['user']['id'] == uid
    assert next_users['users'][0]['user'] is None
    assert all_users['users'][0]['totals']['requestCount'] == 2
    for key, value, count in [('provider','groq',2), ('model','m',3), ('status','error',1), ('purpose','absent',0)]:
        filtered = dict(params, **{key:value})
        assert client.get(PATHS[0], params=filtered).json()['totals']['requestCount'] == count
        assert client.get(PATHS[2], params=filtered).json()['total'] == count
        grouped = client.get(PATHS[1], params=filtered).json()['users']
        assert sum(x['totals']['requestCount'] for x in grouped) == count
    selected = dict(params, userId=uid)
    assert client.get(PATHS[0], params=selected).json()['totals']['requestCount'] == 2
    users = client.get(PATHS[1], params=dict(selected, pageSize=1)).json()
    assert users['total'] == 1
    assert users['users'][0]['user']['id'] == uid
    assert users['users'][0]['totals']['unknownCostCount'] == 1
    first = client.get(PATHS[2], params=dict(selected, pageSize=1)).json()
    second = client.get(PATHS[2], params=dict(selected, pageSize=1, page=2)).json()
    assert first['total'] == second['total'] == 2
    assert [first['events'][0]['id'], second['events'][0]['id']] == ['analytics-b', 'analytics-a']
    assert first['events'][0]['totalTokens'] is None
    assert client.get(PATHS[0], params=dict(selected, pageSize=1, page=99)).json() == client.get(PATHS[0], params=selected).json()
    activity_params = dict(period='7d', eventType='analytics.test')
    assert client.get(PATHS[3], params=activity_params).json()['total'] == 2
    assert client.get(PATHS[3], params=dict(activity_params,userId=uid)).json()['total'] == 1
    activity_first = client.get(PATHS[3], params=dict(activity_params,pageSize=1)).json()
    activity_next = client.get(PATHS[3], params=dict(activity_params,pageSize=1,page=2)).json()
    assert [activity_first['events'][0]['id'], activity_next['events'][0]['id']] == ['analytics-1','analytics-0']
    for path in PATHS:
        assert client.get(path, params={'userId':'missing'}).json()['error']['code'] == 'USER_NOT_FOUND'
        assert client.get(path, params={'userId':'missing'}).status_code == 404
        assert client.get(path, params={'userId':empty}).status_code == 200
    assert client.get(PATHS[0], params={'userId':empty}).json()['totals']['inputTokens'] == 0
    for path in PATHS[1:]:
        assert client.get(path, params={'userId':empty}).json()['total'] == 0
        assert client.get(path, params={'pageSize':101}).status_code == 422
        assert client.get(path, params={'page':0}).status_code == 422
    for path in PATHS:
        assert client.get(path, params={'period':'bad'}).status_code == 422
        payload = str(client.get(path, params=params).json())
        for secret in ['same-attempts-private', 'private-resource', 'private-correlation', 'password_hash', 'promptVersion']:
            assert secret not in payload
    for role in [UserRole.ADMIN, UserRole.OWNER]:
        actor, _ = _create_identity('analytics-self', role)
        _set_session(client, actor)
        assert client.get('/api/profile/usage', params={'period':'all','userId':uid}).json()['totals']['requestCount'] == 0
        for suffix in ['usage/events','activity']:
            assert client.get('/api/profile/'+suffix, params={'userId':uid}).json()['total'] == 0
        assert client.get('/api/profile/security', params={'userId':uid}).json()['account']['id'] == actor
        if role == UserRole.OWNER:
            from app.core.models import User
            with SessionLocal() as db:
                db.get(User, actor).role = UserRole.USER
                db.commit()
    with SessionLocal() as db:
        for cls, rows in before.items():
            assert [tuple(row) for row in db.execute(select(cls.__table__).order_by(cls.id))] == rows


@pytest.mark.parametrize('period,days', [('7d',7), ('30d',30), ('90d',90), ('all',None)])
def test_admin_period_boundary_and_all_unknown_usage(client, monkeypatch, period, days):
    admin, _ = _create_identity('period-admin', UserRole.ADMIN)
    target, _ = _create_identity('period-target')
    now = datetime(2026,12,15,5,30,tzinfo=timezone.utc)
    monkeypatch.setattr(profile, 'utc_now', lambda: now)
    cutoff = now - timedelta(days=days or 1000)
    with SessionLocal() as db:
        for date in [cutoff, cutoff-timedelta(microseconds=1)]:
            db.add(_usage_event(user_id=target, conversation_id=None, purpose='unknown', provider='groq',
                model='m', status='error', created_at=date, input_tokens=None, output_tokens=None,
                cached_tokens=None, cost=None))
        db.commit()
    _set_session(client, admin)
    params = {'period':period, 'userId':target}
    payload = client.get(PATHS[0],params=params).json()
    assert payload['from'] == (cutoff.isoformat() if days else None)
    count = 1 if days else 2
    assert payload['totals']['requestCount'] == count
    assert payload['totals']['totalTokens'] is None
    assert payload['totals']['knownCostUsd'] is None
    assert payload['totals']['unknownCostCount'] == count
    assert payload['totals']['unknownTokenCount'] == count
    assert client.get(PATHS[2],params=params).json()['total'] == count
