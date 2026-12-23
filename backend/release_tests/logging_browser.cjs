// Real HTTPS/mTLS production-build acceptance; no intercepted application API.
const fs=require('fs'),path=require('path');
const {chromium,expect}=require(path.resolve('frontend/node_modules/@playwright/test'));
const root=process.argv[2],origin='https://localhost:58643';
(async()=>{
 const browser=await chromium.launch({headless:true}),results=[];
 try {
  for(const [width,height,theme] of [[1440,1000,'light'],[1440,1000,'dark'],[390,844,'light'],[390,844,'dark']]){
   const context=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width,height},acceptDownloads:true,
    clientCertificates:[{origin,certPath:path.join(root,'tls/load00.crt'),keyPath:path.join(root,'tls/load00.key')}]});
   const page=await context.newPage(),errors=[];page.setDefaultTimeout(15000);page.on('pageerror',e=>errors.push(String(e)));
   try{
    await page.addInitScript(value=>localStorage.setItem('velorian-theme',value),theme);
    await page.goto(origin+'/admin/generations');await page.waitForLoadState('networkidle');
    await page.getByLabel('Email или логин').fill('alpha00');await page.locator('input[autocomplete="current-password"]').fill('synthetic-password');await page.getByRole('button',{name:'Войти',exact:true}).click();
    await expect(page.getByRole('heading',{name:'Генерации',exact:true})).toBeVisible();
    for(const [route,title] of [['activity','Активность'],['agent-activity','Действия агента'],['security','Безопасность'],['generations','Генерации']]){
     await page.goto(origin+'/admin/'+route);await page.waitForLoadState('networkidle');
     await expect(page.getByRole('heading',{name:title,exact:true})).toBeVisible();await page.reload();await page.waitForLoadState('networkidle');
     await expect(page.getByRole('heading',{name:title,exact:true})).toBeVisible();
     expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
    }
    await expect(page.locator('html')).toHaveAttribute('data-theme',theme);
    const model=page.getByRole('textbox',{name:'Модель',exact:true});await model.fill('absent-model');await expect(page.getByText('Генерации не найдены.')).toBeVisible();await model.fill('');
    const response=await context.request.get(origin+'/api/admin/generation-runs');expect(response.status()).toBe(200);
    for(const status of ['completed','stopped','failed']){
     const filtered=await context.request.get(origin+'/api/admin/generation-runs?status='+status);expect(filtered.status()).toBe(200);
     const selected=(await filtered.json()).runs[0];expect(selected?.status).toBe(status);
     await page.goto(origin+'/admin/generations/'+selected.id);await page.waitForLoadState('networkidle');
     await expect(page.getByRole('heading',{name:'Generation Timeline',exact:true})).toBeVisible();
     await expect(page.getByText(/Потеря событий: неизвестна/)).toBeVisible();
    }
    const run=(await response.json()).runs[0];expect(run).toBeTruthy();
    await page.goto(origin+'/admin/generations/'+run.id);await page.waitForLoadState('networkidle');
    await expect(page.getByRole('heading',{name:'Generation Timeline',exact:true})).toBeVisible();
    await page.getByRole('button',{name:'Обновить',exact:true}).click();
    await expect(page.getByText(/Потеря событий: неизвестна/)).toBeVisible();
    const downloaded=page.waitForEvent('download');await page.getByRole('button',{name:'Экспорт диагностики',exact:true}).click();
    const download=await downloaded;expect(download.suggestedFilename()).toBe('velorian-diagnostics.json');
    const text=fs.readFileSync(await download.path(),'utf8');expect(text.includes(run.id)).toBe(false);expect(JSON.parse(text).export_schema_version).toBe(1);
    await page.screenshot({path:path.join(root,`logging-${width}-${theme}.png`),fullPage:true});
    expect(errors).toEqual([]);results.push({width,theme,liveApi:true,export:true,errors});
   }finally{await context.close();}
  }
  fs.writeFileSync(path.join(root,'logging-browser.json'),JSON.stringify(results,null,2));console.log(JSON.stringify(results));
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1)});
