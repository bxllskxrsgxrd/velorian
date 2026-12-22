"""Bounded reproducible PR.6.1 load. Real HTTP/DB/S3, synthetic AI transport."""
import argparse
import asyncio
import io
import json
import math
from pathlib import Path
import ssl
import subprocess
import time
from uuid import uuid4
import httpx
from PIL import Image, ImageDraw, ImageFont
from docx import Document
from pypdf import PdfWriter
from prometheus_client.parser import text_string_to_metric_families

REPO=Path(__file__).resolve().parents[2]
class Acceptance:
    def __init__(self,root):
        self.root=Path(root);self.seed=json.loads((self.root/'seed.json').read_text());self.results={};self.samples=[]
        self.compose=['docker','compose','--env-file',str(self.root/'test.env'),'-p','velorian-pr61-acceptance','-f',str(REPO/'docker-compose.yml'),'-f',str(self.root/'override.yaml')]
    def run(self,args):
        r=subprocess.run(args,capture_output=True,text=True,timeout=30);assert r.returncode==0,r.stderr[-600:];return r.stdout
    async def metrics(self):
        raw=await asyncio.to_thread(self.run,self.compose+['exec','-T','backend','python','-c',"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/metrics',timeout=5).read().decode())"])
        samples=[s for f in text_string_to_metric_families(raw) for s in f.samples]
        return {s.name+str(sorted(s.labels.items())):s.value for s in samples if s.name.startswith(('acceptance_','velorian_active_operations'))}
    async def sampler(self):
        while True:
            metrics=await self.metrics()
            raw=await asyncio.to_thread(self.run,['docker','stats','--no-stream','--format','{{json .}}','velorian-pr61-acceptance-backend-1'])
            row=json.loads(raw);metrics.update(cpu_percent=float(row['CPUPerc'].strip('%')),ram_percent=float(row['MemPerc'].strip('%')),memory=row['MemUsage'],timestamp=time.time())
            self.samples.append(metrics);await asyncio.sleep(.2)
    def context(self,i):
        ctx=ssl.create_default_context(cafile=str(self.root/'tls/server.crt'));ctx.load_cert_chain(str(self.root/f'tls/load{i:02}.crt'),str(self.root/f'tls/load{i:02}.key'));return ctx
    async def login(self,i):
        c=httpx.AsyncClient(base_url='https://localhost:58643',verify=self.context(i),trust_env=False,timeout=40)
        c.headers['X-CSRF-Token']=(await c.get('/api/auth/csrf')).json()['csrfToken']
        r=await c.post('/api/auth/login',json={'identifier':f'alpha{i:02}','password':'synthetic-password'});assert r.status_code==200,r.text
        c.headers['X-CSRF-Token']=r.json()['csrfToken'];return c
    async def first(self,c,conversation,prompt='slow-mock load admission',key=None):
        start=time.perf_counter()
        async with c.stream('POST','/api/conversations/'+conversation+'/stream',data={'prompt':prompt,'model_id':'gpt-oss-120b'},headers={'X-Request-ID':key or str(uuid4())}) as r:
            if r.status_code!=200:
                await r.aread();return dict(status=r.status_code,code=r.json().get('error',{}).get('code'),seconds=time.perf_counter()-start)
            meta=None
            async for line in r.aiter_lines():
                event=json.loads(line)
                if event['type'] in ('meta','snapshot'):meta=event
                if event['type']=='error':return dict(status=200,error=event,seconds=time.perf_counter()-start)
                if event['type']=='delta':return dict(status=200,meta=meta,seconds=time.perf_counter()-start)
        return dict(status=200,error='no delta',seconds=time.perf_counter()-start)
    async def stop(self,c,row):
        if 'meta' in row:
            r=await c.post('/api/messages/'+row['meta']['assistantMessageId']+'/stop-generation');assert r.status_code==200,r.text
    async def read_wave(self,clients,n):
        latencies=[];statuses=[]
        async def user(i):
            paths=['/api/projects','/api/conversations','/api/conversations/'+self.seed[i]['ordinary']]*10
            for path in paths:
                t=time.perf_counter();r=await clients[i].get(path);latencies.append((time.perf_counter()-t)*1000);statuses.append(r.status_code)
        await asyncio.gather(*(user(i) for i in range(n)))
        values=sorted(latencies)
        self.results[f'http_{n}']=dict(sessions=n,operations=len(values),p50_ms=values[len(values)//2],p95_ms=values[math.ceil(.95*len(values))-1],max_ms=max(values),success=statuses.count(200),unexpected=sum(s!=200 for s in statuses))
    async def generation_wave(self,clients,n):
        gate=asyncio.Event()
        async def user(i):await gate.wait();return await self.first(clients[i],self.seed[i]['scoped'])
        tasks=[asyncio.create_task(user(i)) for i in range(n)];gate.set();rows=await asyncio.gather(*tasks)
        accepted=[i for i,r in enumerate(rows) if 'meta' in r]
        assert len(accepted)==2,rows
        assert all('meta' in r or r.get('code')=='AI_GENERATION_LIMIT' for r in rows),rows
        self.results[f'generation_{n}']=dict(sessions=n,accepted=len(accepted),controlled=n-len(accepted),unexpected=0,first_delta_seconds=[rows[i]['seconds'] for i in accepted])
        await asyncio.gather(*(self.stop(clients[i],rows[i]) for i in accepted));await asyncio.sleep(.2)
    async def concurrency_edges(self,clients):
        key=str(uuid4());first=await self.first(clients[0],self.seed[0]['scoped'],key=key)
        assert 'meta' in first,first
        duplicate=await self.first(clients[0],self.seed[0]['scoped'],key=key)
        assert duplicate.get('meta',{}).get('generationRunId',first['meta']['generationRunId'])==first['meta']['generationRunId']
        other=await self.first(clients[0],self.seed[0]['ordinary']);assert other.get('code')=='AI_USER_GENERATION_LIMIT',other
        second=await self.first(clients[1],self.seed[1]['scoped']);assert 'meta' in second,second
        third=await self.first(clients[2],self.seed[2]['scoped']);assert third.get('code')=='AI_GENERATION_LIMIT',third
        async with clients[0].stream('GET','/api/generation-runs/'+first['meta']['generationRunId']+'/stream',params={'conversation_id':self.seed[0]['scoped'],'assistant_message_id':first['meta']['assistantMessageId']}) as r:
            event=json.loads(await anext(r.aiter_lines()));assert event['type']=='snapshot' and event['content']
        await self.stop(clients[0],first);await self.stop(clients[1],second)
        self.results['idempotency_reconnect_limits']=True
    async def documents(self,clients):
        image=Image.new('RGB',(2500,1600),'white');draw=ImageDraw.Draw(image);font=ImageFont.load_default(size=36)
        for n in range(24):draw.text((50,30+n*60),'Synthetic OCR acceptance document line '+str(n),font=font,fill='black')
        png=io.BytesIO();image.save(png,format='PNG');payload=png.getvalue()
        gate=asyncio.Event()
        async def upload(i):
            await gate.wait();t=time.perf_counter();r=await clients[i].post('/api/knowledge/files',files={'file':('ocr.png',payload,'image/png')});return dict(status=r.status_code,seconds=time.perf_counter()-t,code=r.json().get('error',{}).get('code'))
        tasks=[asyncio.create_task(upload(i)) for i in range(3)];gate.set();rows=await asyncio.gather(*tasks)
        assert sum(r['status']==200 for r in rows)==1,rows
        assert all(r['status']==200 or r.get('code')=='FILE_PROCESSING_BUSY' for r in rows),rows
        doc=Document()
        for n in range(500):doc.add_paragraph('Synthetic document '+str(n)+' content '*30)
        out=io.BytesIO();doc.save(out)
        writer=PdfWriter()
        for _ in range(90):writer.add_blank_page(width=612,height=792)
        pdf=io.BytesIO();writer.write(pdf)
        sequential=[]
        for name,data,kind in [('document.docx',out.getvalue(),'application/vnd.openxmlformats-officedocument.wordprocessingml.document'),('document.pdf',pdf.getvalue(),'application/pdf')]:
            t=time.perf_counter();r=await clients[0].post('/api/knowledge/files',files={'file':(name,data,kind)});sequential.append(dict(name=name,status=r.status_code,seconds=time.perf_counter()-t));assert r.status_code==200,r.text
        self.results['documents']=dict(concurrent_ocr=rows,sequential=sequential)
    async def run_all(self,resume=False):
        if resume:
            self.results=json.loads((self.root/"load-results.json").read_text())
            self.samples=self.results.pop("samples",[])
        async with httpx.AsyncClient(base_url='https://localhost:58643',verify=self.context(0),trust_env=False,timeout=5) as probe:
            for _ in range(60):
                try:
                    if (await probe.get('/health/ready')).status_code==200:break
                except httpx.HTTPError:pass
                await asyncio.sleep(.2)
        clients=await asyncio.gather(*(self.login(i) for i in range(15)));sampler=asyncio.create_task(self.sampler())
        try:
            if not resume:
                for n in (5,10,15):await self.read_wave(clients,n);await self.generation_wave(clients,n)
            await self.concurrency_edges(clients);await self.documents(clients)
            # Complete a generation to schedule real MemoryJob while another streams.
            async def complete():
                r=await clients[3].post('/api/conversations/'+self.seed[3]['scoped']+'/stream',data={'prompt':'Запомни: я предпочитаю ответы на русском языке и краткое изложение решений для этого проекта.'});assert r.status_code==200;return [json.loads(x) for x in r.text.splitlines()]
            result=await complete();assert result[-1]['type']=='done',result[-1]
            active=await self.first(clients[4],self.seed[4]['scoped'])
            overlap=await self.metrics()
            self.results['memory_overlap']=overlap
            await self.stop(clients[4],active)
            self.results['memory_and_generation']=True
            for _ in range(30):
                metrics=await self.metrics()
                if all(v==0 for k,v in metrics.items() if k.startswith('velorian_active_operations')):break
                await asyncio.sleep(.2)
            self.results['resources_after']=metrics
            assert all(v==0 for k,v in metrics.items() if k.startswith('velorian_active_operations')),metrics
        finally:
            sampler.cancel()
            try:await sampler
            except asyncio.CancelledError:pass
            await asyncio.gather(*(c.aclose() for c in clients))
            self.results['samples']=self.samples
            (self.root/'load-results.json').write_text(json.dumps(self.results,indent=2))
        print(json.dumps({k:v for k,v in self.results.items() if k!='samples'},indent=2))

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('root',type=Path);p.add_argument('--resume',action='store_true');a=p.parse_args();asyncio.run(Acceptance(a.root).run_all(a.resume))
