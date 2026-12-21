// Manual P.9 E2E: run only against projects_browser_server.py on 8019
// with projects.vite.config.ts on 4189; uses synthetic users and mock AI.
import { chromium, expect } from '@playwright/test';
const browser = await chromium.launch({ headless: true });
let failures = 0;
try {
 for (const width of [1440,390]) {
  const page = await browser.newPage({ viewport: { width, height: 900 }, colorScheme: 'dark' });
  page.setDefaultTimeout(5000);
  const errors = []; page.on('pageerror', e => errors.push(e.message));
  let injectedFailure = false;
  const consoleErrors = []; page.on('console', m => { if(m.type() === 'error' && !injectedFailure) consoleErrors.push(m.text()); });
  const tag = `p9-${width}-${Date.now()}`;
  async function check(name, run) { try { await run(); console.log('PASS', width, name); } catch (e) { failures++; console.log('FAIL', width, name, e.message.slice(0,700)); await page.screenshot({path:`/tmp/p9-${width}-${name.replace(/\W/g,'_')}.png`}); } }
  async function menu() { if(width>760)return; const open=page.getByRole('button',{name:'Открыть историю'}); await open.waitFor({state:'visible'}); if(!await page.locator('.chat-sidebar--open').count())await open.click();await expect(page.locator('.chat-sidebar')).toHaveClass(/chat-sidebar--open/); }
  async function createProject(name) {
   await menu(); await page.getByRole('button',{name:'Создать проект',exact:true}).click();
   await page.getByLabel('Название проекта').fill(name); await page.getByRole('button',{name:'Создать',exact:true}).click();
   await expect(page.getByRole('dialog')).toHaveCount(0);
   await page.locator('.project-section').getByRole('button',{name,exact:true}).click(); await expect(page.getByRole('heading',{name,exact:true})).toBeVisible();
  }
  // Register only synthetic data through the real HTTP API, then authenticate in the UI.
  const csrf = await page.request.get('http://127.0.0.1:4189/api/auth/csrf');
  const token = (await csrf.json()).csrfToken;
  const registered = await page.request.post('http://127.0.0.1:4189/api/auth/register',{headers:{'X-CSRF-Token':token},data:{login:tag,email:`${tag}@example.com`,password:'strong-password'}});
  if (!registered.ok()) throw new Error(await registered.text());
  await page.context().clearCookies();
  await page.goto('http://127.0.0.1:4189/'); await page.waitForLoadState('networkidle', { timeout: 20000 });
  await check('login', async()=> { await page.getByLabel('Email или логин').fill(tag); await page.locator('input[autocomplete="current-password"]').fill('strong-password'); await page.getByRole('button',{name:'Войти',exact:true}).click(); await expect(page.getByRole('textbox',{name:'Введите запрос'})).toBeVisible(); });
  // Anonymous session discovery intentionally returns 401 before UI login.
  consoleErrors.length = 0;
  await check('project-create',()=>createProject('Project A'));
  let chatUrl;
  await check('first-stream',async()=>{await page.getByRole('textbox',{name:'Введите запрос'}).fill('Первый запрос проекта A');await page.getByRole('button',{name:'Отправить сообщение'}).click();await expect(page).toHaveURL(/\/chat\/(?!new)/);chatUrl=page.url();await expect(page.getByText('Привет, мир!',{exact:true})).toBeVisible({timeout:15000});});
  await check('reopen-reload',async()=> { await page.reload();await expect(page.getByText('Привет, мир!',{exact:true})).toBeVisible(); await expect(page.locator('.chat-page__project-link')).toHaveText('Project A'); });
  await check('project-two',()=>createProject('Project B'));
  await check('draft-files-isolation',async()=>{
   await page.getByRole('textbox',{name:'Введите запрос'}).fill('Draft B');
   await page.getByRole('button',{name:'Открыть меню действий'}).click();
   await page.locator('input[type=file]').setInputFiles({name:'b.txt',mimeType:'text/plain',buffer:Buffer.from('project B attachment')});
   await menu();await page.locator('.project-section').getByRole('button',{name:'Project A',exact:true}).click();await expect(page.getByRole('textbox',{name:'Введите запрос'})).toHaveValue('');
   await menu();await page.locator('.project-section').getByRole('button',{name:'Project B',exact:true}).click();await expect(page.getByRole('textbox',{name:'Введите запрос'})).toHaveValue('Draft B');await expect(page.getByText('b.txt',{exact:true})).toBeVisible();
  });
  await check('late-failure-draft-isolation',async()=>{
   await menu();await page.locator('.project-section').getByRole('button',{name:'Project A',exact:true}).click();
   await expect(page.getByRole('heading',{name:'Project A',exact:true})).toBeVisible();
   await page.getByRole('textbox',{name:'Введите запрос'}).fill('Failed draft A');
   await page.getByRole('button',{name:'Открыть меню действий'}).click();await page.locator('input[type=file]').setInputFiles({name:'a.txt',mimeType:'text/plain',buffer:Buffer.from('A attachment')});
   let release, arrived;const gate=new Promise(resolve=>{release=resolve;});const intercepted=new Promise(resolve=>{arrived=resolve;});
   const handler=async route=>{if(route.request().method()!=='POST')return route.continue();arrived();await gate;await route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({error:{code:'BACKEND_UNAVAILABLE',message:'Synthetic P9.1 failure'}})});};
   injectedFailure = true;
   await page.route('**/api/conversations',handler);
   try {
    await page.getByRole('button',{name:'Отправить сообщение'}).click();await intercepted;
    await menu();await page.locator('.project-section').getByRole('button',{name:'Project B',exact:true}).click();await expect(page.getByRole('heading',{name:'Project B',exact:true})).toBeVisible();
    await page.getByRole('textbox',{name:'Введите запрос'}).fill('New B draft');release();
    // Wait for the failed operation to settle before checking the new draft.
    await expect.poll(()=>page.getByRole('button',{name:'Отправить сообщение'}).count()).toBe(1);
    await expect(page.getByRole('textbox',{name:'Введите запрос'})).toHaveValue('New B draft');await expect(page.getByText('b.txt',{exact:true})).toBeVisible();await expect(page.getByText('a.txt',{exact:true})).toHaveCount(0);
    await menu();await page.locator('.project-section').getByRole('button',{name:'Project A',exact:true}).click();await expect(page.getByRole('heading',{name:'Project A',exact:true})).toBeVisible();
    await expect(page.getByRole('textbox',{name:'Введите запрос'})).toHaveValue('Failed draft A');await expect(page.getByText('a.txt',{exact:true})).toBeVisible();await expect(page.getByText('b.txt',{exact:true})).toHaveCount(0);
   } finally {release();await page.unroute('**/api/conversations',handler);injectedFailure=false;}
  });
  await check('search-icon-keyboard',async()=>{
   await menu(); await page.getByRole('button',{name:'Поиск диалогов',exact:true}).click();
   await page.getByRole('combobox').fill('Первый запрос'); await expect(page.getByRole('option').first()).toBeVisible(); await page.getByRole('combobox').press('ArrowDown'); await page.getByRole('combobox').press('Enter');
   await expect(page).toHaveURL(chatUrl); await expect(page.getByText('Привет, мир!',{exact:true})).toBeVisible();
  });
  await check('search-shortcut',async()=> { for(const key of ['Control+k','Meta+k']) {await page.keyboard.press(key);await expect(page.getByRole('combobox')).toBeVisible();await page.getByRole('combobox').press('Escape'); await expect(page.getByRole('combobox')).toHaveCount(0);} });
  await check('collapse-persist',async()=>{await menu();await page.locator('.project-section__toggle').click();await page.reload();await menu();await expect(page.locator('.project-section__toggle')).toHaveAttribute('aria-expanded','false');await page.locator('.project-section__toggle').click();});
  await check('archive-restore',async()=>{
   await page.getByRole('button',{name:'Действия с проектом «Project A»'}).click();await page.getByRole('button',{name:'Архивировать',exact:true}).click();await page.getByRole('dialog').getByRole('button',{name:'Архивировать',exact:true}).click();await expect(page.getByRole('dialog')).toHaveCount(0);
   await expect(page.getByRole('textbox',{name:'Введите запрос'})).toBeDisabled();await expect(page).toHaveURL(chatUrl);
   await expect(page.getByRole('button',{name:'Редактировать сообщение'})).toHaveCount(0);await expect(page.getByRole('button',{name:'Повторить',exact:true})).toHaveCount(0);
   await page.getByRole('button',{name:'Архив проектов',exact:true}).click();await page.getByRole('button',{name:'Действия с проектом «Project A»'}).click();await page.getByRole('button',{name:'Восстановить',exact:true}).click();await page.getByRole('dialog').getByRole('button',{name:'Восстановить',exact:true}).click();await expect(page.getByRole('textbox',{name:'Введите запрос'})).toBeEnabled();await expect(page).toHaveURL(chatUrl);
   await page.getByRole('button',{name:'Активные проекты',exact:true}).click();await page.getByRole('button',{name:'Действия с проектом «Project A»'}).click();await page.getByRole('button',{name:'Архивировать',exact:true}).click();await page.getByRole('dialog').getByRole('button',{name:'Архивировать',exact:true}).click();await expect(page.getByRole('dialog')).toHaveCount(0);
   await page.getByRole('button',{name:'Архив проектов',exact:true}).click(); await page.locator('.project-section').getByRole('button',{name:'Project A',exact:true}).click();await expect(page.getByRole('textbox',{name:'Введите запрос'})).toBeDisabled();await page.getByRole('button',{name:'Восстановить проект',exact:true}).click();await expect(page.getByRole('textbox',{name:'Введите запрос'})).toBeEnabled();
  });
  await check('ordinary-chat',async()=>{await menu();await page.getByRole('button',{name:'Новый чат',exact:true}).click();await expect(page.getByRole('heading',{name:'Введи запрос',exact:true})).toBeVisible();await page.getByRole('textbox',{name:'Введите запрос'}).fill('Обычный запрос');await page.getByRole('button',{name:'Отправить сообщение'}).click();await expect(page.getByText('Привет, мир!',{exact:true})).toBeVisible();await expect(page.locator('.chat-page__project-link')).toHaveCount(0);});
  await check('project-pagination-shared-scroll',async()=>{
   const csrf = (await (await page.request.get('http://127.0.0.1:4189/api/auth/csrf')).json()).csrfToken;
   for(let i=0;i<23;i++) { const r=await page.request.post('http://127.0.0.1:4189/api/projects',{headers:{'X-CSRF-Token':csrf},data:{name:`Pagination ${i}`}});expect(r.ok()).toBe(true); }
   await page.reload();await menu();
   const active = page.getByRole('button',{name:'Активные проекты',exact:true});if(await active.isVisible())await active.click();
   await expect(page.locator('.project-section .chat-sidebar__select').first()).toBeVisible();
   await expect.poll(async()=>{await page.locator('.chat-sidebar__conversations').evaluate(el=>{el.scrollTop=el.scrollHeight});return page.locator('.project-section .chat-sidebar__select').count();}).toBe(25);
   expect(await page.locator('.chat-sidebar__conversations').evaluate(el=>el.scrollHeight>el.clientHeight)).toBe(true);
   await expect(page.getByRole('button',{name:'Поиск диалогов',exact:true})).toBeVisible();await expect(page.locator('.chat-sidebar__account-wrap')).toBeVisible();
   await page.locator('.project-section .chat-sidebar__more').last().click();
   const menuRect = await page.locator('.project-section .chat-sidebar__context-menu').boundingBox();const viewportRect = await page.locator('.chat-sidebar__conversations').boundingBox();
   expect(menuRect.y).toBeGreaterThanOrEqual(viewportRect.y);expect(menuRect.y+menuRect.height).toBeLessThanOrEqual(viewportRect.y+viewportRect.height+1);
  });
  await check('responsive-console',async()=>{expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);expect(errors).toEqual([]);expect(consoleErrors).toEqual([]);expect(await page.locator('html').getAttribute('data-theme')).toBe('dark');await page.screenshot({path:`/tmp/p9-final-${width}.png`});});
  await page.close();
 }
} finally { await browser.close(); }
process.exitCode = failures ? 1 : 0;
