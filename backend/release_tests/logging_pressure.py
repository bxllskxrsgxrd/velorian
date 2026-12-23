"""Bounded concurrent retention/read exercise on the disposable LOG.7 stand."""
import asyncio
import json
from pathlib import Path
from logging_load import LoggingAcceptance

INSERT='''
from datetime import datetime,timedelta,timezone
from uuid import uuid4
from app.core.database import SessionLocal
from app.core.models import ActivityEvent,SecurityAuditEvent
old=datetime.now(timezone.utc)-timedelta(days=1000)
with SessionLocal() as db:
 for kind,count in [('conversation.created',600),('CONTEXT_BUILD_FINISHED',300)]:
  db.add_all([ActivityEvent(id=str(uuid4()),event_type=kind,resource_type='conversation',status='success',created_at=old) for _ in range(count)])
 db.add_all([SecurityAuditEvent(id=str(uuid4()),event_type='security.authentication',schema_version=1,actor_type='anonymous',status='success',created_at=old,envelope='{}') for _ in range(300)])
 db.commit()
print('1200 synthetic expired telemetry rows committed')
'''


async def main(root):
    a=LoggingAcceptance(root);clients=await asyncio.gather(*(a.login(i) for i in range(15)))
    try:
        before=await a.metrics()
        reads=asyncio.create_task(a.read_wave(clients,15))
        await asyncio.to_thread(a.run,a.compose+['exec','-T','backend','python','-c',INSERT])
        await reads
        initial=sum(v for k,v in before.items() if k.startswith('velorian_logging_retention_deleted_total'))
        for _ in range(50):
            after=await a.metrics();deleted=sum(v for k,v in after.items() if k.startswith('velorian_logging_retention_deleted_total'))-initial
            if deleted>=1200:break
            await asyncio.sleep(.2)
        assert deleted==1200 and a.results['http_15']['unexpected']==0
        fault=await clients[0].post('/api/conversations/'+a.seed[0]['scoped']+'/stream',data={'prompt':'fault-mock synthetic controlled provider failure'})
        assert fault.status_code==200 and any(json.loads(line)['type']=='error' for line in fault.text.splitlines())
        report={'rows_deleted_during_reads':deleted,'http':a.results['http_15'],'fault_run':True,'after':after}
        (Path(root)/'pressure.json').write_text(json.dumps(report,indent=2));print(json.dumps({'retention_rows':deleted,'unexpected_http':0,'fault_run':True}))
    finally:await asyncio.gather(*(client.aclose() for client in clients))


if __name__=='__main__':
    import sys
    asyncio.run(main(Path(sys.argv[1])))
