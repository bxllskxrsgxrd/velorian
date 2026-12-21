"""Send deliberately sensitive synthetic values and inspect only test diagnostics."""
import argparse
import json
from pathlib import Path
import ssl
import subprocess
import httpx
REPO=Path(__file__).resolve().parents[2]
def main(root):
    root=Path(root).resolve()
    base=['docker','compose','--env-file',str(root/'test.env'),'-p','velorian-pr5-acceptance',
        '-f',str(REPO/'docker-compose.yml'),'-f',str(root/'override.yaml')]
    def run(*args):
        r=subprocess.run(base+list(args),cwd=REPO,capture_output=True,text=True,timeout=30)
        assert r.returncode==0,r.stderr[-500:]
        return r.stdout
    context=ssl.create_default_context(cafile=str(root/'tls/server.crt'))
    context.load_cert_chain(str(root/'tls/bob.crt'),str(root/'tls/bob.key'))
    marker='SYNTHETIC_DIAGNOSTIC_SECRET_7c9a'
    with httpx.Client(base_url='https://localhost:58443',verify=context,trust_env=False) as c:
        c.headers['X-CSRF-Token']=c.get('/api/auth/csrf').json()['csrfToken']
        assert c.post('/api/auth/login',json={'identifier':'nobody@example.invalid','password':marker}).status_code==401
        assert c.get('/api/unknown-'+marker+'?token='+marker,headers={'X-Request-ID':marker,'Cookie':'auth='+marker}).status_code==404
        assert c.get('/metrics?token='+marker).status_code==404
        assert c.get('/health/live').json()=={'status':'ok'}
    logs=run('exec','-T','backend','python','-c',"from pathlib import Path; print(''.join(p.read_text() for p in Path('/app/logs').glob('observability.jsonl*')))")
    logs+=run('exec','-T','frontend','sh','-c','cat /var/log/velorian/proxy.jsonl*')
    logs+=run('logs','--no-color','backend','frontend')
    for secret in (marker,'pr5-isolated-password','pr5-isolated-auth-secret-at-least-32-characters',
        'velorian_test_only_s3','private synthetic contents','Synthetic acceptance prompt'):
        assert secret not in logs, 'Sensitive synthetic content entered diagnostics'
    metrics=run('exec','-T','backend','python','-c',"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())")
    assert marker not in metrics
    print(json.dumps({'diagnostic_privacy':True,'public_metrics_denied':True,'sources':'persistent JSONL, Docker logs, metrics'}))
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('root',type=Path);main(p.parse_args().root)
