const fs=require('fs');
const path=require('path');
const {chromium,expect}=require(path.resolve('frontend/node_modules/@playwright/test'));
const root=process.argv[2], seed=JSON.parse(fs.readFileSync(path.join(root,'seed.json')))[2];
const origin='https://localhost:58643';
(async()=>{
 const browser=await chromium.launch({headless:true});
 const context=await browser.newContext({ignoreHTTPSErrors:true,clientCertificates:[{origin,certPath:path.join(root,'tls/bob.crt'),keyPath:path.join(root,'tls/bob.key')}]});
 const page=await context.newPage();page.setDefaultTimeout(12000);
 const errors=[],assets=[],streamPosts=[];
 page.on('pageerror',e=>errors.push(String(e)));
 page.on('console',m=>{if(m.type()==='error')errors.push(m.text())});
 page.on('response',r=>{const p=new URL(r.url()).pathname;if(p.startsWith('/assets/'))assets.push({path:p,status:r.status(),type:r.headers()['content-type']});});
 page.on('request',r=>{if(r.method()==='POST'&&new URL(r.url()).pathname.endsWith('/stream'))streamPosts.push(r.url())});
 try{
  const noCert=await browser.newContext({ignoreHTTPSErrors:true});
  try{const p=await noCert.newPage();const response=await p.goto(origin+'/chat/'+seed.ordinary).catch(()=>null);if(response&&response.status()===200)throw Error('mTLS bypass');}finally{await noCert.close()}
  await page.goto(origin+'/chat/'+seed.ordinary);await expect(page.getByRole('button',{name:'Войти',exact:true})).toBeVisible();
  await page.getByLabel('Email или логин').fill('alpha02');await page.locator('input[autocomplete="current-password"]').fill('synthetic-password');await page.getByRole('button',{name:'Войти',exact:true}).click();
  await expect(page.getByRole('textbox',{name:'Введите запрос'})).toBeVisible();errors.length=0;
  const routes=['/chat/'+seed.ordinary,'/projects/'+seed.project,'/chat/'+seed.scoped,'/knowledge','/knowledge/new','/profile/usage','/settings','/admin/usage'];
  for(const route of routes){await page.goto(origin+route);await expect(page.locator('#root')).not.toBeEmpty();await page.reload();await expect(page.locator('#root')).not.toBeEmpty();}
  await page.goto(origin+'/chat/'+seed.ordinary);await page.goBack();await page.goForward();await page.waitForLoadState('networkidle');await expect(page.getByRole('textbox',{name:'Введите запрос'})).toBeVisible();
  await page.keyboard.press(process.platform==='darwin'?'Meta+k':'Control+k');await expect(page.getByRole('dialog')).toBeVisible();await page.keyboard.press('Escape');
  await page.goto(origin+'/nonexistent/deep/path');await expect(page.getByRole('textbox',{name:'Введите запрос'})).toBeVisible();
  const missing=await context.request.get(origin+'/assets/js/missing.js');expect(missing.status()).toBe(404);
  const nestedMissing=await context.request.get(origin+'/chat/assets/js/missing.js');expect(nestedMissing.status()).toBe(404);
  expect((await missing.text()).startsWith('<!doctype html>')).toBeFalsy();
  expect((await context.request.get(origin+'/metrics')).status()).toBe(404);
  expect((await context.request.get(origin+'/health/live')).status()).toBe(200);
  expect((await context.request.get(origin+'/health/ready')).status()).toBe(200);
  await page.goto(origin+'/chat/'+seed.ordinary);await page.getByRole('textbox',{name:'Введите запрос'}).fill('slow-mock reload recovery');await page.getByRole('button',{name:'Отправить сообщение',exact:true}).click();
  await page.getByText(/Mock fragment/).first().waitFor();
  const runUrl=origin+'/api/conversations/'+seed.ordinary+'/generation';
  const before=await(await context.request.get(runUrl)).json();await page.reload();
  await page.getByText(/Mock fragment/).first().waitFor();
  const after=await(await context.request.get(runUrl)).json();expect(typeof before.generation.runId).toBe('string');expect(before.generation.runId.length).toBeGreaterThan(0);expect(after.generation.runId).toBe(before.generation.runId);
  expect(streamPosts.length).toBe(1);
  const stop=page.getByRole('button',{name:'Остановить генерацию',exact:true});if(await stop.count()){await stop.click();await stop.waitFor({state:'hidden'});}await page.waitForTimeout(1200);
  expect(errors).toEqual([]);expect(assets.length).toBeGreaterThan(0);
  expect(assets.filter(a=>a.status!==200||!(/javascript|css|image|font/.test(a.type||'')))).toEqual([]);
  const rows=JSON.parse(fs.readFileSync(path.join(root,'seed.json')));
  async function memoryProbe(chat, included, excluded){
   await page.goto(origin+'/chat/'+chat);await page.waitForLoadState('networkidle');
   const input=page.getByRole('textbox',{name:'Введите запрос'});await expect(input).toBeVisible();await input.fill('MEMORY_PROBE language private project goal');
   const reply=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().endsWith('/stream'));await page.getByRole('button',{name:'Отправить сообщение',exact:true}).click();const response=await reply;expect(response.status(),await response.text()).toBe(200);
   await page.getByRole('button',{name:'Остановить генерацию',exact:true}).waitFor({state:'hidden',timeout:20000});
   for(const fact of included)await expect(page.getByText(new RegExp(fact)).last()).toBeVisible();
   for(const fact of excluded)expect(await page.getByText(new RegExp(fact)).count()).toBe(0);
  }
  await memoryProbe(seed.scoped,['Global synthetic language','Private project fact 02'],['Private project fact 03']);
  await memoryProbe(seed.ordinary,['Global synthetic language'],['Private project fact 02','Private project fact 03']);
  const foreign=await context.request.get(origin+'/api/conversations/'+rows[3].scoped);expect(foreign.status()).toBe(404);
  console.log('scoped memory UI: own project/global and ordinary isolation passed; foreign conversation 404');
  console.log(JSON.stringify({routes:routes.length,assets:assets.length,streamPosts:streamPosts.length,reconnectRun:after.generation.runId,errors,missingStatus:missing.status(),nestedMissingStatus:nestedMissing.status()}));
 }finally{await context.close();await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
