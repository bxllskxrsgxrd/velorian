"""Closed alpha policy, operator provisioning, and HTTP security boundaries."""
import json
import os
import subprocess
import sys
from dataclasses import replace

import pytest
from sqlalchemy import select

from app.admin import admin_cli
from app.auth import auth_routes
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.models import User


@pytest.mark.parametrize(('app_env', 'value', 'allowed'), [
    ('production', None, False), ('production', '', False),
    ('production', 'invalid', False), ('production', 'false', False),
    ('production', '0', False), ('production', 'off', False),
    ('production', 'no', False), ('production', 'TRUE', True),
    ('production', '1', True), ('production', ' yes ', True),
    ('production', 'on', True), ('development', None, True),
    ('test', None, True), ('development', 'false', False),
])
def test_registration_policy_at_http_boundary(client, monkeypatch, app_env, value, allowed):
    env = {'PATH': os.environ.get('PATH', ''), 'PYTHON_DOTENV_DISABLED': '1', 'APP_ENV': app_env}
    if value is not None:
        env['ALLOW_REGISTRATION'] = value
    result = subprocess.run([sys.executable, '-c',
        'import json; from app.core.config import settings; print(json.dumps(settings.allow_registration))'],
        env=env, capture_output=True, text=True, check=True)
    policy = json.loads(result.stdout)
    monkeypatch.setattr(auth_routes, 'settings', replace(settings, allow_registration=policy))
    identity = 'policy-' + os.urandom(5).hex()
    response = client.post('/api/auth/register', json={
        'login': identity, 'email': identity + '@example.com', 'password': 'strong-password'})
    assert response.status_code == (200 if allowed else 403)
    if not allowed:
        assert response.json()['error']['code'] == 'REGISTRATION_DISABLED'
        with SessionLocal() as db:
            assert db.scalar(select(User).where(User.login == identity)) is None


def production_settings(**overrides):
    return replace(settings, **dict(dict(app_env='production',
        database_url='postgresql://test:test@localhost/test', file_storage_driver='s3',
        s3_bucket='test', s3_access_key='test', s3_secret_key='test',
        cookie_secure=True, cors_origins=('https://alpha.example.com',)), **overrides))


@pytest.mark.parametrize('overrides', [
    {'cookie_secure': False}, {'auth_secret': ''}, {'auth_secret': 'short'},
    {'auth_secret': 'velorian-development-secret-change-me'},
    {'cors_origins': ()}, {'cors_origins': ('*',)},
    {'cors_origins': ('http://alpha.example.com',)},
    {'cors_origins': ('https://alpha.example.com/path',)},
    {'cors_origins': ('https://user:pass@alpha.example.com',)},
])
def test_unsafe_production_security_settings_fail_before_startup(overrides):
    with pytest.raises(RuntimeError):
        production_settings(**overrides).validate_production()


def test_valid_production_and_development_security_settings():
    production_settings().validate_production()
    replace(settings, cookie_secure=False, cors_origins=('*',)).validate_production()


def test_operator_provisioning_login_and_permissions(client, monkeypatch, capsys):
    monkeypatch.setattr(auth_routes, 'settings', replace(settings, allow_registration=False, cookie_secure=True))
    identity = 'invited-' + os.urandom(5).hex()
    passwords = iter(['strong-password', 'strong-password'])
    monkeypatch.setattr(admin_cli.getpass, 'getpass', lambda prompt: next(passwords))
    assert admin_cli.main(['create-user', '--login', identity, '--email', identity + '@example.com']) == 0
    output = capsys.readouterr().out
    assert 'strong-password' not in output
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.login == identity))
        assert user.role == 'user'
        user_id = user.id
    client.base_url = 'https://testserver'
    response = client.post('/api/auth/login', json={'identifier': identity, 'password': 'strong-password'})
    assert response.status_code == 200
    assert response.json()['user'] == {'id': user_id, 'login': identity, 'email': identity + '@example.com', 'role': 'user'}
    session_cookie = next(c for c in response.headers.get_list('set-cookie') if c.startswith('velorian_session='))
    assert 'HttpOnly' in session_cookie and 'Secure' in session_cookie and 'SameSite=lax' in session_cookie
    assert client.get('/api/auth/me').status_code == 200
    assert client.get('/api/admin/users').status_code == 403
    client.headers['X-CSRF-Token'] = response.json()['csrfToken']
    assert client.patch('/api/admin/users/' + user_id + '/role', json={'role': 'admin'}).status_code == 403


def test_operator_rejects_invalid_duplicate_and_mismatched_accounts(client, monkeypatch, capsys):
    monkeypatch.setattr(admin_cli.getpass, 'getpass', lambda prompt: 'strong-password')
    identity = 'duplicate-' + os.urandom(5).hex()
    args = ['create-user', '--login', identity, '--email', identity + '@example.com']
    assert admin_cli.main(args) == 0
    assert admin_cli.main(args) == 1
    assert admin_cli.main(['create-user', '--login', 'bad login', '--email', 'invalid']) == 1
    passwords = iter(['strong-password', 'different-password'])
    monkeypatch.setattr(admin_cli.getpass, 'getpass', lambda prompt: next(passwords))
    assert admin_cli.main(['create-user', '--login', identity + '-new', '--email', 'new@example.com']) == 1
    with SessionLocal() as db:
        assert db.scalar(select(User).where(User.login == identity + '-new')) is None


def test_cors_and_csrf_boundaries(client):
    allowed = client.options('/api/auth/login', headers={
        'Origin': 'http://localhost:5173', 'Access-Control-Request-Method': 'POST',
        'Access-Control-Request-Headers': 'X-CSRF-Token,Content-Type'})
    assert allowed.status_code == 200
    assert allowed.headers['access-control-allow-origin'] == 'http://localhost:5173'
    denied = client.options('/api/auth/login', headers={
        'Origin': 'https://untrusted.example', 'Access-Control-Request-Method': 'POST'})
    assert denied.status_code == 400
    assert 'access-control-allow-origin' not in denied.headers
    client.headers.pop('X-CSRF-Token')
    response = client.post('/api/auth/login', json={'identifier': 'somebody', 'password': 'strong-password'})
    assert response.status_code == 403
    assert response.json()['error']['code'] == 'CSRF_INVALID'


def test_operator_refuses_password_input_without_echo_protection(client, monkeypatch, capsys):
    import getpass
    import warnings

    def unsafe_prompt(prompt):
        warnings.warn('Password input may be echoed.', getpass.GetPassWarning)
        return 'strong-password'

    monkeypatch.setattr(admin_cli.getpass, 'getpass', unsafe_prompt)
    identity = 'no-tty-' + os.urandom(5).hex()
    assert admin_cli.main(['create-user', '--login', identity, '--email', identity + '@example.com']) == 1
    assert 'strong-password' not in capsys.readouterr().out
    with SessionLocal() as db:
        assert db.scalar(select(User).where(User.login == identity)) is None


def test_production_csrf_cookie_is_secure_and_readable(client, monkeypatch):
    from app.auth import csrf
    monkeypatch.setattr(csrf, 'settings', replace(settings, cookie_secure=True))
    client.base_url = 'https://testserver'
    response = client.get('/api/auth/csrf')
    cookie = response.headers['set-cookie']
    assert 'Secure' in cookie and 'SameSite=lax' in cookie
    assert 'HttpOnly' not in cookie
    client.headers['X-CSRF-Token'] = response.json()['csrfToken']
    assert client.post('/api/conversations', json={'title': 'no session'}).status_code == 401
