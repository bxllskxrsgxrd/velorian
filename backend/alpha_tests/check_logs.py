"""Verify bounded proxy journals survive recreation (synthetic Compose only)."""
import argparse
import json
from pathlib import Path
import subprocess
import ssl
import httpx

REPO=Path(__file__).resolve().parents[2]
def main(root):
    root=Path(root).resolve()
    base=['docker','compose','--env-file',str(root/'test.env'),'-p','velorian-pr5-acceptance',
        '-f',str(REPO/'docker-compose.yml'),'-f',str(root/'override.yaml')]
    def run(*args):
        r=subprocess.run(base+list(args),cwd=REPO,capture_output=True,text=True,timeout=60)
        assert r.returncode==0,r.stderr[-1000:]
        return r.stdout.strip()
    context=ssl.create_default_context(cafile=str(root/'tls/server.crt'))
    context.load_cert_chain(str(root/'tls/bob.crt'),str(root/'tls/bob.key'))
    with httpx.Client(verify=context,trust_env=False) as client:
        for _ in range(7):
            assert client.get('https://localhost:58443/health/live').status_code==200
            run('exec','-T','frontend','sh','-c','ALPHA_PROXY_LOG_MAX_BYTES=1 /docker-entrypoint.d/40-alpha-log-rotation.sh --once')
    assert run('exec','-T','frontend','sh','-c','test -f /var/log/velorian/proxy.jsonl; echo $?')=='0', 'Proxy journal must be persistent'
    # Trigger rotation with the same operator script and a deliberately smaller
    # threshold; actual request logs already exist and must remain in .1.
    before=run('exec','-T','frontend','sh','-c','sha256sum /var/log/velorian/proxy.jsonl.1').split()[0]
    run('up','-d','--no-deps','--force-recreate','frontend')
    after=run('exec','-T','frontend','sh','-c','sha256sum /var/log/velorian/proxy.jsonl.1').split()[0]
    assert before==after
    names=run('exec','-T','frontend','sh','-c','find /var/log/velorian -type f | wc -l')
    assert int(names)==6
    print(json.dumps({'persistent_proxy_journal':True,'rotation':True,'maximum_files':6}))

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('root',type=Path);main(p.parse_args().root)
