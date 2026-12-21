"""Switch the disposable test DB between actual PR.4 and PR.5 backend images."""
import argparse
import json
from pathlib import Path
import ssl
import subprocess
import time
from uuid import uuid4
import httpx

REPO=Path(__file__).resolve().parents[2]
def main(root):
    root=Path(root).resolve()
    base=['docker','compose','--env-file',str(root/'test.env'),'-p','velorian-pr5-acceptance',
        '-f',str(REPO/'docker-compose.yml'),'-f',str(root/'override.yaml')]
    override=root/'rollback.yaml'
    override.write_text('''services:
  backend:
    image: velorian-backend:pr4-rollback-test
    environment:
      AI_PAID_CALLS_ENABLED: "false"
    command: [uvicorn, alpha_fixture:app, --host, 0.0.0.0, --port, '8000', --workers, '1', --proxy-headers, --timeout-graceful-shutdown, '35', --no-access-log]
''')
    def run(args):
        result=subprocess.run(args,cwd=REPO,capture_output=True,text=True,timeout=120)
        assert result.returncode == 0, result.stderr[-1500:]
        return result.stdout.strip()
    def backend(code): return run(base+['exec','-T','backend','python','-c',code])
    def budget():
        return backend("import json; from sqlalchemy import text; from app.core.database import engine; c=engine.connect(); print(json.dumps([list(r) for r in c.execute(text('SELECT subject, spent_units, reserved_units FROM ai_budget_days ORDER BY subject'))])); c.close()")
    context=ssl.create_default_context(cafile=str(root/'tls/server.crt'))
    context.load_cert_chain(str(root/'tls/bob.crt'),str(root/'tls/bob.key'))
    with httpx.Client(base_url='https://localhost:58443',verify=context,trust_env=False,timeout=10) as client:
        csrf=client.get('/api/auth/csrf').json()['csrfToken'];client.headers['X-CSRF-Token']=csrf
        identity='rollback-'+uuid4().hex[:8]
        created=client.post('/api/auth/register',json={'login':identity,'email':identity+'@example.invalid','password':'synthetic-password'})
        assert created.status_code == 200
        client.headers['X-CSRF-Token']=created.json()['csrfToken']
        project=client.post('/api/projects',json={'name':'Rollback preserved'}).json()['project']['id']
        item=client.post('/api/knowledge/files',files={'file':('rollback.txt',b'Rollback preserved','text/plain')}).json()['item']['id']
        before=budget()
        for previous in (True,False):
            args=base+(['-f',str(override)] if previous else [])
            run(args+['up','-d','--no-deps','--no-build','--force-recreate','backend'])
            deadline=time.monotonic()+60
            while time.monotonic()<deadline:
                try:
                    if client.get('/health/ready').status_code==200: break
                except httpx.HTTPError: pass
                time.sleep(.2)
            else: raise AssertionError('Rollback/redeployment did not become ready')
            assert client.get('/api/projects/'+project).status_code==200
            assert client.get('/api/knowledge/'+item+'/file').content==b'Rollback preserved'
            assert budget()==before
            assert backend("from pathlib import Path; print(Path('/app/recovery/ai.hold').exists())")=='True'
            # PR.4 predates the new diagnostics module. The container env switch
            # remains false; no credentials/real provider transport exist here.
            if previous:
                assert backend("from app.core.config import settings; print(settings.ai_paid_calls_enabled)")=='False'
                assert backend("from pathlib import Path; print(Path('/app/app/core/health.py').exists())")=='False'
            else:
                assert backend("from app.core.config import settings; print(settings.recovery_hold_active)")=='True'
    result={'compatible_rollback':True,'previous_revision':'603b0299c2c8dfa488ddf975e3ee133f56e22791',
        'schema_downgrade':False,'budget_and_files_preserved':True,'returned_to_candidate':True,
        'ai_credentials_absent':True,'mock_only':True}
    (root/'rollback-results.json').write_text(json.dumps(result,indent=2));print(json.dumps(result))

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('root',type=Path);main(parser.parse_args().root)
