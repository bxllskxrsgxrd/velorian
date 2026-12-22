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
  const second=JSON.parse(fs.readFileSync(path.join(root,'second-memory.json')));
  await memoryProbe(second.scoped,['Global synthetic language','Private project fact 22'],['Private project fact 02','Private project fact 03']);
  await memoryProbe(seed.scoped,['Private project fact 02'],['Private project fact 22','Private project fact 03']);
  console.log('scoped memory UI: own project/global and ordinary isolation passed; foreign conversation 404');
 }finally{await context.close();await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
