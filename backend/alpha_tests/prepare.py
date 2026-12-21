import os, subprocess, pathlib, sys
os.umask(0o077)
root=pathlib.Path(sys.argv[1]).resolve()
root.mkdir(mode=0o700,exist_ok=False)
tls=root/'tls';tls.mkdir(mode=0o700)
def cmd(*args): subprocess.run(args,cwd=tls,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
(tls/'index.txt').touch();(tls/'serial').write_text('1000\n');(tls/'crlnumber').write_text('1000\n');(tls/'newcerts').mkdir()
(tls/'ca.cnf').write_text('''[ca]
default_ca=local
[local]
dir=.
database=$dir/index.txt
new_certs_dir=$dir/newcerts
serial=$dir/serial
crlnumber=$dir/crlnumber
certificate=$dir/clients-ca.crt
private_key=$dir/ca.key
default_md=sha256
default_days=2
default_crl_days=2
policy=policy
[policy]
commonName=supplied
[client]
keyUsage=digitalSignature
extendedKeyUsage=clientAuth
''')
cmd('openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout','ca.key','-out','clients-ca.crt','-days','2','-subj','/CN=PR5 Test Clients CA')
for person in ('alice','bob'):
 cmd('openssl','req','-newkey','rsa:2048','-nodes','-keyout',person+'.key','-out',person+'.csr','-subj','/CN='+person)
 cmd('openssl','ca','-batch','-config','ca.cnf','-extensions','client','-in',person+'.csr','-out',person+'.crt','-notext')
cmd('openssl','ca','-config','ca.cnf','-gencrl','-out','clients.crl')
cmd('openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout','server.key','-out','server.crt','-days','2','-subj','/CN=localhost','-addext','subjectAltName=DNS:localhost,IP:127.0.0.1')
for p in tls.glob('*.key'): p.chmod(0o600)
(root/'test.env').write_text('''APP_REVISION=pr5-candidate
ALPHA_TLS_DIR=TLS_DIRECTORY
APP_PORT=58443
APP_BIND_IP=127.0.0.1
POSTGRES_PASSWORD=pr5-isolated-password
AUTH_SECRET=pr5-isolated-auth-secret-at-least-32-characters
DATABASE_URL=postgresql+psycopg://velorian:pr5-isolated-password@postgres:5432/velorian
PUBLIC_ORIGIN=https://localhost:58443
AI_PAID_CALLS_ENABLED=true
AI_USER_DAILY_BUDGET_USD=10
AI_APP_DAILY_BUDGET_USD=20
AI_PRICING_JSON={"groq":{"openai/gpt-oss-120b":{"input_per_million_usd":"1","output_per_million_usd":"1"},"qwen/qwen3.8-27b":{"input_per_million_usd":"1","output_per_million_usd":"1"}}}
GROQ_API_KEY=
GEMINI_API_KEY=
S3_ENDPOINT=http://s3:9000
S3_BUCKET=pr5-synthetic
S3_ACCESS_KEY=velorian_test
S3_SECRET_KEY=velorian_test_only_s3
ALLOW_REGISTRATION=true
'''.replace('TLS_DIRECTORY', str(tls)))
(root/'test.env').chmod(0o600)

repo=pathlib.Path(__file__).resolve().parents[2]
(root/'override.yaml').write_text("""services:
  backend:
    volumes:
      - FIXTURE:/app/alpha_fixture.py:ro
    command: [uvicorn, alpha_fixture:app, --host, 0.0.0.0, --port, '8000', --workers, '1', --proxy-headers, --timeout-graceful-shutdown, '35', --no-access-log, --log-config, /app/uvicorn-log.json]
  s3:
    image: chrislusf/seaweedfs:latest@sha256:f26673b1a6c7545d8b68f70513ebe07b71d2c5d1173357039e5b679bcb5ea168
    command: server -volume.max=64 -s3 -s3.port=9000 -s3.config=/etc/seaweedfs/s3.json -dir=/data -ip=localhost -ip.bind=0.0.0.0
    volumes:
      - S3_CONFIG:/etc/seaweedfs/s3.json:ro
    networks: [database]
    tmpfs: [/data]
""".replace('FIXTURE',str(repo/'backend/alpha_tests/fixture.py')).replace('S3_CONFIG',str(repo/'backend/integration_tests/s3.json')))
print('Prepared synthetic PR.5 targets')
