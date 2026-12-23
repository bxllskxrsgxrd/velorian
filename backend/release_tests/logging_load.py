"""LOG.7 controlled comparison on the existing disposable HTTPS/mTLS mock-AI stand."""
import argparse
import asyncio
import json
import math
import subprocess
import time
from pathlib import Path
from prometheus_client.parser import text_string_to_metric_families
from load import Acceptance


def percentile(values,p):
    ordered=sorted(values)
    return ordered[max(0,math.ceil(p*len(ordered))-1)]


class LoggingAcceptance(Acceptance):
    async def metrics(self):
        raw=await asyncio.to_thread(self.run,self.compose+['exec','-T','backend','python','-c',
            "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/metrics',timeout=5).read().decode())"])
        prefixes=('acceptance_','velorian_active_operations','velorian_logging_','process_resident_memory_bytes','process_cpu_seconds_total')
        return {s.name+str(sorted(s.labels.items())):s.value for f in text_string_to_metric_families(raw) for s in f.samples if s.name.startswith(prefixes)}

    async def read_wave(self,clients,n):
        values=[];statuses=[]
        async def user(i):
            for path in ['/api/projects','/api/conversations','/api/conversations/'+self.seed[i]['ordinary']]*10:
                before=time.perf_counter();response=await clients[i].get(path)
                values.append((time.perf_counter()-before)*1000);statuses.append(response.status_code)
        before=await self.metrics()
        await asyncio.gather(*(user(i) for i in range(n)))
        self.results[f'http_{n}']={'sessions':n,'operations':len(values),'success':statuses.count(200),'unexpected':sum(s!=200 for s in statuses),
            'p50_ms':percentile(values,.5),'p95_ms':percentile(values,.95),'p99_ms':percentile(values,.99),'max_ms':max(values),
            'metrics_before':before,'metrics_after':await self.metrics()}


async def main(root,label,documents,read_only=False):
    a=LoggingAcceptance(root);clients=await asyncio.gather(*(a.login(i) for i in range(15)))
    sampler=asyncio.create_task(a.sampler())
    try:
        a.results['label']=label
        a.results['before']=await a.metrics()
        for n in (5,10,15):
            await a.read_wave(clients,n)
            if not read_only:await a.generation_wave(clients,n)
        if not read_only:await a.concurrency_edges(clients)
        if documents:await a.documents(clients)
        if not read_only:
            response=await clients[3].post('/api/conversations/'+a.seed[3]['scoped']+'/stream',data={'prompt':'Запомни: я предпочитаю ответы на русском языке и краткое изложение решений для этого проекта.'})
            assert response.status_code==200 and json.loads(response.text.splitlines()[-1])['type']=='done'
        for _ in range(60):
            metrics=await a.metrics()
            active=[v for k,v in metrics.items() if k.startswith(('acceptance_mock_active','velorian_active_operations','acceptance_db_checked_out'))]
            if all(v==0 for v in active):break
            await asyncio.sleep(.2)
        assert all(v==0 for v in active),metrics
        a.results['after']=metrics;a.results['resources_released']=True
    finally:
        sampler.cancel()
        try:await sampler
        except asyncio.CancelledError:pass
        await asyncio.gather(*(c.aclose() for c in clients))
        a.results['samples']=a.samples
        (Path(root)/f'{label}-load.json').write_text(json.dumps(a.results,indent=2))
    print(json.dumps({key:value for key,value in a.results.items() if key.startswith(('http_','generation_'))},indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('root');parser.add_argument('--label',required=True);parser.add_argument('--documents',action='store_true');parser.add_argument('--read-only',action='store_true')
    args=parser.parse_args();asyncio.run(main(args.root,args.label,args.documents,args.read_only))
