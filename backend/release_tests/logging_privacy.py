"""Synthetic canaries across real HTTP, SQL envelopes, owned gzip, readers and export."""
import asyncio
import json
from pathlib import Path
from load import Acceptance

CANARY='LOG7_PRIVATE_PAYLOAD_8a14'


async def main(root):
    a=Acceptance(root);client=await a.login(0)
    try:
        conversation=a.seed[0]['scoped']
        response=await client.post('/api/conversations/'+conversation+'/stream',data={'prompt':CANARY},headers={'X-Request-ID':'canary-attempt','Authorization':'Bearer '+CANARY})
        assert response.status_code==200
        meta=json.loads(response.text.splitlines()[0]);rid=meta['generationRunId']
        await client.get('/api/not-a-route-'+CANARY,params={'token':CANARY})
        outputs=[]
        for path in ['/api/admin/activity','/api/admin/agent-activity','/api/admin/security',f'/api/admin/generation-runs/{rid}/timeline']:
            r=await client.get(path);assert r.status_code==200;outputs.append(r.text)
        exported=await client.post(f'/api/admin/generation-runs/{rid}/diagnostics/export');assert exported.status_code==200;outputs.append(exported.text)
        assert all(CANARY not in output for output in outputs)
        inspect='''
import gzip,io,json,urllib.request
from pathlib import Path
from sqlalchemy import select
from app.core.database import SessionLocal
from app.core.models import ActivityEvent,SecurityAuditEvent
marker='LOG7_PRIVATE_PAYLOAD_8a14'
files=list(Path('/app/logs').glob('observability.jsonl*'));assert len(files)<100
for p in files:
 if p.name.endswith('.tmp'):continue
 assert not p.is_symlink() and p.stat().st_size<=16384
 if p.suffix=='.gz':
  with gzip.GzipFile(fileobj=io.BytesIO(p.read_bytes())) as zipped:data=zipped.read(16385)
 else:data=p.read_bytes()
 assert len(data)<=16384
 assert marker.encode() not in data, 'canary in owned diagnostics'
with SessionLocal() as db:
 for model in (ActivityEvent,SecurityAuditEvent):
  for row in db.execute(select(model.__table__)):
   assert marker not in str(tuple(row)), 'canary in SQL telemetry'
metrics=urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode();assert marker not in metrics
print(json.dumps({'sql_envelopes':True,'owned_jsonl_gzip':len(files),'metrics':True}))
'''
        raw=await asyncio.to_thread(a.run,a.compose+['exec','-T','backend','python','-c',inspect]);report=json.loads(raw)
        report.update(readers=True,timeline=True,export=True)
        (Path(root)/'privacy.json').write_text(json.dumps(report,indent=2));print(json.dumps(report))
    finally:await client.aclose()


if __name__=='__main__':
    import sys
    asyncio.run(main(Path(sys.argv[1])))
