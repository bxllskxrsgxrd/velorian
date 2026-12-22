"""Additional bounded fault/read traffic on the synthetic PR.6.1 target."""
import argparse,asyncio,json,ssl,subprocess,time
from pathlib import Path
import httpx
REPO=Path(__file__).resolve().parents[2]
async def main(root):
    root=Path(root);base=['docker','compose','--env-file',str(root/'test.env'),'-p','velorian-pr61-acceptance','-f',str(REPO/'docker-compose.yml'),'-f',str(root/'override.yaml')]
    def run(code):
        r=subprocess.run(base+['exec','-T','backend','python','-c',code],capture_output=True,text=True,timeout=20);assert r.returncode==0,r.stderr[-600:];return r.stdout
    ctx=ssl.create_default_context(cafile=str(root/'tls/server.crt'));ctx.load_cert_chain(str(root/'tls/bob.crt'),str(root/'tls/bob.key'))
    report={}
    async with httpx.AsyncClient(base_url='https://localhost:58643',verify=ctx,trust_env=False,timeout=20) as c:
        c.headers['X-CSRF-Token']=(await c.get('/api/auth/csrf')).json()['csrfToken']
        r=await c.post('/api/auth/login',json={'identifier':'alpha08','password':'synthetic-password'});assert r.status_code==200;c.headers['X-CSRF-Token']=r.json()['csrfToken']
        cid=(await c.post('/api/conversations',json={'title':'Slow DB fixture'})).json()['conversation']['id']
        code="from app.core.database import engine;from sqlalchemy import text;import time\nwith engine.begin() as c:\n c.execute(text('SELECT id FROM conversations WHERE id=:id FOR UPDATE'),{'id':'"+cid+"'});print('LOCKED',flush=True);time.sleep(2)"
        proc=await asyncio.create_subprocess_exec(*(base+['exec','-T','backend','python','-c',code]),stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        assert (await proc.stdout.readline()).strip()==b'LOCKED'
        async def patch():
            t=time.perf_counter();r=await c.patch('/api/conversations/'+cid,json={'title':'Lock released'});assert r.status_code==200;return time.perf_counter()-t
        async def reads():
            timings=[]
            for _ in range(10):
                t=time.perf_counter();r=await c.get('/api/projects');assert r.status_code==200;timings.append(time.perf_counter()-t)
            return timings
        delayed,normal=await asyncio.gather(patch(),reads());await proc.wait()
        report['slow_pg']={'held_row_seconds':2,'patch_seconds':delayed,'read_operations':len(normal),'read_max_seconds':max(normal)}
        item=(await c.post('/api/knowledge/files',files={'file':('slow-storage.txt',b'Synthetic slow S3 body','text/plain')})).json()['item']['id']
        await asyncio.to_thread(run,"from pathlib import Path;Path('/tmp/release-slow-s3').touch()")
        try:
            async def get_file():
                t=time.perf_counter();r=await c.get('/api/knowledge/'+item+'/file');assert r.content==b'Synthetic slow S3 body';return time.perf_counter()-t
            delayed,normal=await asyncio.gather(get_file(),reads())
            report['slow_s3']={'injected_seconds':.5,'get_seconds':delayed,'read_operations':len(normal),'read_max_seconds':max(normal)}
        finally:await asyncio.to_thread(run,"from pathlib import Path;Path('/tmp/release-slow-s3').unlink(missing_ok=True)")
        cid=(await c.post('/api/conversations',json={'title':'Mock failure'})).json()['conversation']['id']
        r=await c.post('/api/conversations/'+cid+'/stream',data={'prompt':'fault-mock synthetic provider failure'});events=[json.loads(line) for line in r.text.splitlines()]
        assert any(e['type']=='delta' for e in events) and events[-1]['type']=='error',events
        report['mock_fault']={'http_status':r.status_code,'terminal':events[-1],'partial_delivered':True}
        r=await c.post('/api/conversations/'+cid+'/stream',data={'prompt':'web search test','web_search':'true','search_mode':'web'});events=[json.loads(line) for line in r.text.splitlines()]
        report['web_tools']={'http_status':r.status_code,'terminal':events[-1]};assert events[-1].get('code')=='AI_PRICING_UNAVAILABLE',events[-1]
        # Authorization/CSRF/CORS through the actual perimeter.
        assert (await c.post('/api/projects',json={'name':'Forbidden'},headers={'X-CSRF-Token':'wrong'})).status_code==403
        foreign=json.loads((root/'seed.json').read_text())[9]['ordinary'];assert(await c.get('/api/conversations/'+foreign)).status_code==404
        assert(await c.get('/metrics')).status_code==404
        preflight=await c.options('/api/projects',headers={'Origin':'https://untrusted.invalid','Access-Control-Request-Method':'POST'});assert 'access-control-allow-origin' not in preflight.headers
        assert(await c.get('/api/admin/users')).status_code==403
        report['security']={'csrf':True,'cors':True,'foreign_404':True,'metrics_private':True,'roles':True}
    (root/'fault-results.json').write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2))
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('root');asyncio.run(main(p.parse_args().root))
