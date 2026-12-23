"""Stop only the selected disposable PostgreSQL; verify fail-closed export and recovery."""
import asyncio
import json
from pathlib import Path
from logging_load import LoggingAcceptance


async def main(root):
    a=LoggingAcceptance(root);client=await a.login(0);stopped=False
    try:
        runs=await client.get('/api/admin/generation-runs');assert runs.status_code==200
        rid=runs.json()['runs'][0]['id']
        await asyncio.to_thread(a.run,a.compose+['stop','postgres']);stopped=True
        live=await client.get('/health/live');ready=await client.get('/health/ready')
        denied=await client.post(f'/api/admin/generation-runs/{rid}/diagnostics/export')
        assert live.status_code==200 and ready.status_code==503
        assert denied.status_code>=500 and 'attachment' not in denied.headers.get('content-disposition','')
        await asyncio.to_thread(a.run,a.compose+['up','-d','--wait','postgres']);stopped=False
        for _ in range(60):
            if (await client.get('/health/ready')).status_code==200:break
            await asyncio.sleep(.2)
        else:raise AssertionError('Database readiness did not recover')
        restored=await client.post(f'/api/admin/generation-runs/{rid}/diagnostics/export');assert restored.status_code==200
        report={'live':live.status_code,'ready_during_outage':ready.status_code,'export_during_outage':denied.status_code,
            'ready_after':200,'export_after':restored.status_code,'no_file_during_outage':True,'metrics_after':await a.metrics()}
        (Path(root)/'outage.json').write_text(json.dumps(report,indent=2));print(json.dumps({k:v for k,v in report.items() if k!='metrics_after'}))
    finally:
        if stopped:await asyncio.to_thread(a.run,a.compose+['up','-d','--wait','postgres'])
        await client.aclose()


if __name__=='__main__':
    import sys
    asyncio.run(main(Path(sys.argv[1])))
