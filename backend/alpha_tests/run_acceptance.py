"""Run against ONLY the explicitly prepared, disposable PR.5 Compose project."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import ssl
import subprocess
import time
import threading
from uuid import uuid4
import httpx

REPO = Path(__file__).resolve().parents[2]
PROJECT = 'velorian-pr5-acceptance'


def main(root):
    root = Path(root).resolve()
    compose = ['docker', 'compose', '--env-file', str(root/'test.env'), '-p', PROJECT,
        '-f', str(REPO/'docker-compose.yml'), '-f', str(root/'override.yaml')]
    results = {}
    def run(args, timeout=120):
        result = subprocess.run(args, cwd=REPO, capture_output=True, text=True, timeout=timeout)
        assert result.returncode == 0, (args[:3], result.stderr[-1500:])
        return result.stdout.strip()
    def dc(*args): return run(compose + list(args))
    def backend(code): return dc('exec', '-T', 'backend', 'python', '-c', code)
    def client(person='alice'):
        context = ssl.create_default_context(cafile=str(root/'tls/server.crt'))
        context.load_cert_chain(str(root/f'tls/{person}.crt'), str(root/f'tls/{person}.key'))
        return httpx.Client(base_url='https://localhost:58443', verify=context, trust_env=False, timeout=60)
    def wait_ready(c):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if c.get('/health/ready').status_code == 200: return
            except httpx.HTTPError: pass
            time.sleep(.25)
        raise AssertionError('Backend did not become ready')
    def budget():
        return json.loads(backend("import json; from sqlalchemy import text; from app.core.database import engine; c=engine.connect(); print(json.dumps([list(r) for r in c.execute(text('SELECT subject, spent_units, reserved_units FROM ai_budget_days ORDER BY subject'))])); c.close()"))
    def create_stream(c, conversation):
        stream = c.stream('POST', '/api/conversations/'+conversation+'/stream',
            data={'prompt': 'Synthetic acceptance prompt', 'model_id': 'gpt-oss-120b'}, headers={'X-Request-ID': str(uuid4())})
        response = stream.__enter__()
        assert response.status_code == 200, response.read()
        lines = response.iter_lines()
        started = time.monotonic()
        meta = None
        for line in lines:
            event = json.loads(line)
            if event['type'] == 'meta': meta = event
            if event['type'] == 'error': raise AssertionError(event)
            if event['type'] == 'delta': break
        assert meta is not None
        delay = time.monotonic()-started
        assert delay < 5, 'Proxy buffered the streaming body'
        return stream, meta, round(delay, 3)

    dc('config', '-q')
    with client() as alice, client('bob') as bob:
        wait_ready(alice)
        assert alice.get('/health/live').json() == {'status': 'ok'}
        assert alice.get('/health/ready').json() == {'status': 'ready'}
        for path in ('/metrics', '/metrics/', '/metrics?token=synthetic-secret'):
            assert alice.get(path).status_code == 404
        assert 'velorian_dependency_ready' in backend("import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())")
        context = ssl.create_default_context(cafile=str(root/'tls/server.crt'))
        with httpx.Client(verify=context, trust_env=False) as outsider:
            try:
                assert outsider.get('https://localhost:58443/api/config').status_code >= 400
            except httpx.HTTPError: pass
        for service in ('backend', 'postgres'):
            cid = dc('ps', '-q', service)
            ports = json.loads(run(['docker', 'inspect', '--format', '{{json .NetworkSettings.Ports}}', cid]))
            assert all(value is None for value in ports.values())
        observed = alice.get('/api/acceptance/network', headers={'X-Forwarded-For': '203.0.113.99', 'X-Forwarded-Proto': 'http'}).json()
        assert observed['scheme'] == 'https' and observed['client'] != '203.0.113.99'
        direct = json.loads(backend("import urllib.request; r=urllib.request.Request('http://127.0.0.1:8000/api/acceptance/network',headers={'X-Forwarded-For':'203.0.113.99','X-Forwarded-Proto':'https'}); print(urllib.request.urlopen(r).read().decode())"))
        assert direct == {'scheme': 'http', 'client': '127.0.0.1'}
        results['health_https_metrics_forwarded_isolation'] = True
        for c, name in ((alice, 'alice'), (bob, 'bob')):
            c.headers['X-CSRF-Token'] = c.get('/api/auth/csrf').json()['csrfToken']
            identity = name+'-'+uuid4().hex[:8]
            response = c.post('/api/auth/register', json={'login': identity, 'email': identity+'@example.invalid', 'password': 'synthetic-password'})
            assert response.status_code == 200, response.text
            assert any('Secure' in cookie and 'HttpOnly' in cookie for cookie in response.headers.get_list('set-cookie'))
            c.headers['X-CSRF-Token'] = response.json()['csrfToken']
        project = alice.post('/api/projects', json={'name':'Synthetic alpha'}).json()['project']['id']
        conversation = alice.post('/api/conversations', json={'projectId':project, 'title':'Synthetic Alpha'}).json()['conversation']['id']
        knowledge = alice.post('/api/knowledge/files', files={'file':('notes.txt', b'private synthetic contents', 'text/plain')})
        assert knowledge.status_code == 200, knowledge.text
        key = knowledge.json()['item']['id']
        assert bob.get('/api/knowledge/'+key+'/file').status_code == 404
        results['secure_cookies_users'] = True
        stream, meta, delay = create_stream(alice, conversation)
        stream.__exit__(None,None,None)
        before_reconnect = budget()
        with alice.stream('GET', '/api/generation-runs/'+meta['generationRunId']+'/stream', params={
            'conversation_id': conversation, 'assistant_message_id':meta['assistantMessageId']}) as response:
            first = json.loads(next(response.iter_lines()))
            assert first['type'] == 'snapshot' and first['content']
        assert budget() == before_reconnect
        stop = alice.post('/api/messages/'+meta['assistantMessageId']+'/stop-generation')
        assert stop.status_code == 200 and stop.json()['generation']['status'] == 'stopped'
        results['stream_stop_reconnect'] = {'first_delta_seconds': delay}

        for service in ('postgres', 's3'):
            dependency = dc('ps', '-q', service)
            run(['docker', 'pause', dependency])
            started = time.monotonic()
            response = alice.get('/health/ready')
            assert response.status_code == 503 and response.json() == {'status':'not_ready'}
            assert time.monotonic()-started < 5
            assert alice.get('/health/live').status_code == 200
            run(['docker', 'unpause', dependency])
            wait_ready(alice)
        results['bounded_dependency_outages'] = True

        # A controlled, actual subprocess with a sleep grandchild exercises the
        # production process group cleanup without expensive artificial files.
        with ThreadPoolExecutor(1) as pool:
            upload = pool.submit(alice.post, '/api/knowledge/files', files={'file':('slow.txt', b'controlled slow parser', 'text/plain')})
            for _ in range(50):
                active = backend("from pathlib import Path; print(len(list(Path('/tmp').glob('velorian-processing-*'))))")
                if int(active): break
                time.sleep(.1)
            assert int(active) > 0
            assert alice.get('/health/live').status_code == 200
            started = time.monotonic()
            dc('stop', 'backend')
            assert upload.result().status_code == 200
            results['active_file_shutdown_seconds'] = round(time.monotonic()-started, 3)
        dc('start', 'backend'); wait_ready(alice)
        assert backend("from pathlib import Path; print(len(list(Path('/tmp').glob('velorian-processing-*'))))") == '0'

        stream, meta, delay = create_stream(alice, conversation)
        stream.__exit__(None,None,None)
        prior = budget()
        dc('restart', 'backend'); wait_ready(alice)
        after = budget()
        assert after == prior, (prior,after)
        run_state = alice.get('/api/generation-runs/'+meta['generationRunId'], params={'conversation_id': conversation}).json()
        assert run_state['generation']['status'] == 'interrupted', run_state
        assert alice.get('/api/knowledge/'+key+'/file').content == b'private synthetic contents'
        results['active_generation_restart_budgets'] = True

        # Exercise the shipped monitor with a real Docker engine and container metrics.
        monitor = subprocess.run([str(REPO/'backend/.venv/bin/python'), str(REPO/'scripts/alpha-check.py'),
            '--project', PROJECT, '--compose', str(REPO/'docker-compose.yml'), '--env-file', str(root/'test.env'),
            '--override', str(root/'override.yaml'), '--state', str(root/'monitor-state.json')], capture_output=True,text=True)
        assert monitor.returncode in (0,1), monitor.stderr
        result = json.loads(monitor.stdout or monitor.stderr)
        assert 'snapshot' in result and result['snapshot']['ready']
        results['operator_monitor'] = True

        backend("from pathlib import Path; Path('/app/recovery/ai.hold').write_text('Synthetic recovery reconciliation required')")
        log_before = int(backend("from pathlib import Path; print(Path('/app/logs/observability.jsonl').stat().st_size)"))
        dc('up', '-d', '--no-deps', '--force-recreate', 'backend'); wait_ready(alice)
        assert backend("from app.core.config import settings; print(settings.recovery_hold_active)") == 'True'
        assert int(backend("from pathlib import Path; print(Path('/app/logs/observability.jsonl').stat().st_size)")) >= log_before
        blocked = backend("import asyncio; from app.providers import paid_calls; from app.core.errors import AppError\nasync def forbidden(**kw): raise AssertionError('Provider invoked')\nasync def check():\n try: await paid_calls.completion(forbidden,{'model':'mock'},user_id='synthetic',correlation_id='hold',purpose='chat',event_id='hold')\n except AppError as e: print(e.code)\nasyncio.run(check())")
        assert blocked == 'AI_RECOVERY_HOLD'
        assert alice.get('/health/ready').status_code == 200
        assert alice.get('/api/knowledge/'+key+'/file').status_code == 200
        results['persistent_hold_logs_read_only_access'] = True

        # CRL reload must refuse the former certificate even with a valid app cookie.
        def openssl(*args):
            subprocess.run(['openssl',*args],cwd=root/'tls',check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        openssl('ca','-config','ca.cnf','-revoke','alice.crt')
        openssl('ca','-config','ca.cnf','-gencrl','-out','clients.crl.new')
        dc('exec','-T','frontend','nginx','-t')
        connected = threading.Event()
        def old_connection():
            with client() as c:
                try:
                    with c.stream('GET', '/api/acceptance/ticks') as response:
                        for line in response.iter_lines():
                            connected.set()
                except httpx.HTTPError:
                    return True
            return True
        with ThreadPoolExecutor(1) as pool:
            old = pool.submit(old_connection)
            assert connected.wait(3)
            started = time.monotonic()
            (root/'tls/clients.crl.new').replace(root/'tls/clients.crl')
            dc('exec','-T','frontend','nginx','-t')
            dc('exec','-T','frontend','nginx','-s','reload')
            assert old.result(timeout=8)
        time.sleep(1)
        try: assert alice.get('/api/auth/me').status_code >= 400
        except httpx.HTTPError: pass
        with client() as revoked:
            try: assert revoked.get('/api/config').status_code >= 400
            except httpx.HTTPError: pass
        assert bob.get('/api/auth/me').status_code == 200
        results['individual_revocation_seconds'] = round(time.monotonic()-started,3)
        results['synthetic_only'] = True
        (root/'results.json').write_text(json.dumps(results,indent=2))
        print(json.dumps(results,indent=2))


if __name__ == '__main__':
    parser=argparse.ArgumentParser(); parser.add_argument('root',type=Path)
    main(parser.parse_args().root)
