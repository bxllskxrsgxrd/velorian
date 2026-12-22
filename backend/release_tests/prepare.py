"""Prepare private PR.6.1 fixtures; no Docker start, working DB or dotenv access."""
import argparse
import os
from pathlib import Path
import subprocess
import sys


def main(root):
    os.umask(0o077)
    root=Path(root).resolve()
    repo=Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable,str(repo/'backend/alpha_tests/prepare.py'),str(root)],check=True)
    env=root/'test.env'
    env.write_text(env.read_text().replace('APP_REVISION=pr5-candidate','APP_REVISION=pr61-candidate')
        .replace('APP_PORT=58443','APP_PORT=58643').replace('https://localhost:58443','https://localhost:58643')
        .replace('pr5-synthetic','pr61-synthetic').replace('ALLOW_REGISTRATION=true','ALLOW_REGISTRATION=false'))
    override=root/'override.yaml'
    override.write_text(override.read_text().replace(str(repo/'backend/alpha_tests/fixture.py')+':/app/alpha_fixture.py:ro',
        str(repo/'backend/release_tests/fixture.py')+':/app/release_fixture.py:ro\n      - '+str(repo/'backend/release_tests/seed.py')+':/app/release_seed.py:ro')
        .replace('alpha_fixture:app','release_fixture:app'))
    for i in range(15):
        name=f'load{i:02}'
        commands=[['openssl','req','-newkey','rsa:2048','-nodes','-keyout',name+'.key','-out',name+'.csr','-subj','/CN='+name],
            ['openssl','ca','-batch','-config','ca.cnf','-extensions','client','-in',name+'.csr','-out',name+'.crt','-notext']]
        for command in commands: subprocess.run(command,cwd=root/'tls',check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        (root/'tls'/(name+'.key')).chmod(0o600)
    print('Prepared independent synthetic PR.6.1 targets and certificates')

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('root',type=Path);main(p.parse_args().root)
