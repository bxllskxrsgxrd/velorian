import { expect, test, type Page } from '@playwright/test';

const longTitle = 'Основной чат с очень длинным названием для проверки сокращения '.repeat(3);
const date = '2026-12-23T10:00:00Z';
const nav = (page: Page) => page.getByRole('navigation', { name: 'Навигация чата' });

async function install(page: Page, theme = 'light', projectState?: 'active' | 'archived') {
	await page.addInitScript((value) => localStorage.setItem('velorian-theme', value), theme);
	let chats = [
		{ id: 'a', title: longTitle, projectId: projectState ? 'project' : null, createdAt: date, updatedAt: date },
		{ id: 'b', title: 'Второй чат', projectId: null, createdAt: date, updatedAt: date },
	];
	const messages = Array.from({ length: 32 }, (_, index) => ({ id: `m-${index}`, role: index % 2 ? 'assistant' : 'user',
		content: `Сообщение ${index + 1}. ${'Длинная переписка для проверки неподвижного заголовка. '.repeat(4)}`, status: 'done', attachments: [] }));
	const project = { id: 'project', name: 'Проект', archivedAt: projectState === 'archived' ? date : null, createdAt: date, updatedAt: date };
	const unexpected: string[] = [], errors: string[] = [];
	let creates = 0;
	page.on('pageerror', (error) => errors.push(error.message));
	await page.route('**/api/**', async (route) => {
		const request = route.request(), url = new URL(request.url()), path = url.pathname, method = request.method();
		if (!path.startsWith('/api/')) return route.continue();
		const json = (body: unknown) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) });
		if (path === '/api/auth/me') return json({ user: { id: 'synthetic', login: 'synthetic', email: 'synthetic@example.test', role: 'user' } });
		if (path === '/api/auth/csrf') return json({ csrfToken: 'synthetic-csrf' });
		if (path === '/api/config') return json({ attachmentLimits: { maxAttachments: 10, maxFileSize: 10485760, maxTotalSize: 26214400 }, aiModels: [], defaultAiModelId: null });
		if (path === '/api/conversations' && method === 'GET') return json({ conversations: chats.filter((chat) => !chat.projectId) });
		if (path === '/api/conversations' && method === 'POST') { creates += 1; return json({ conversation: {} }); }
		if (/^\/api\/conversations\/[^/]+\/generation$/.test(path)) return json({ generation: null });
		if (path === '/api/projects') return json({ projects: projectState && (url.searchParams.get('archived') === 'true') === Boolean(project.archivedAt) ? [project] : [], page: 1, pageSize: 20, total: projectState ? 1 : 0, totalPages: 1 });
		if (path === '/api/projects/project') return json({ project });
		const match = path.match(/^\/api\/conversations\/([^/]+)$/);
		if (match) {
			if (method === 'PATCH') chats = chats.map((chat) => chat.id === match[1] ? { ...chat, title: request.postDataJSON().title as string } : chat);
			if (method === 'DELETE') { chats = chats.filter((chat) => chat.id !== match[1]); return route.fulfill({ status: 204 }); }
			return json({ conversation: { ...chats.find((chat) => chat.id === match[1]), messages } });
		}
		unexpected.push(`${method} ${path}`);
		return route.fulfill({ status: 501, body: '{}' });
	});
	return { unexpected, errors, creates: () => creates };
}

async function noOverflow(page: Page) {
	expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth && document.body.scrollWidth <= innerWidth)).toBe(true);
}

for (const width of [320, 390, 576, 768, 1024]) {
	for (const theme of ['light', 'dark']) {
		test(`${width}px ${theme}: fixed navbar, bounded title/menu and no overflow`, async ({ page }, info) => {
			await page.setViewportSize({ width, height: 844 });
			const fixture = await install(page, theme);
			await page.goto('/chat/a');
			await page.waitForLoadState('networkidle');
			await expect(nav(page)).toBeVisible();
			await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
			await expect(page.locator('.chat-page__topbar')).toBeHidden();
			await expect(nav(page)).toHaveCSS('position', 'fixed');
			const initial = await nav(page).boundingBox();
			expect(initial?.y).toBe(0);
			await page.locator('.chat-page').evaluate((element) => { element.scrollTop = 0; });
			const bodyTop = await page.locator('.chat-page__body').evaluate((element) => element.getBoundingClientRect().top);
			expect(bodyTop).toBeGreaterThanOrEqual(initial!.height);
			await page.locator('.chat-page').evaluate((element) => { element.scrollTop = 500; });
			await expect.poll(() => page.locator('.chat-page').evaluate((element) => element.scrollTop)).toBeGreaterThan(0);
			expect(await nav(page).boundingBox()).toEqual(initial);
			expect(await nav(page).locator('.mobile-chat-navbar__title > span').evaluate((element) => element.scrollWidth > element.clientWidth)).toBe(true);
			for (const button of await nav(page).locator(':scope > button').all()) {
				const box = await button.boundingBox();
				expect(box!.width).toBeGreaterThanOrEqual(44);
				expect(box!.height).toBeGreaterThanOrEqual(44);
				await expect(button).toHaveCSS('border-top-width', '0px');
				await expect(button).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
			}
			await nav(page).getByRole('button', { name: /Действия с чатом/ }).click();
			const menu = nav(page).getByRole('group');
			const box = await menu.boundingBox();
			expect(box!.x).toBeGreaterThanOrEqual(0);
			expect(box!.x + box!.width).toBeLessThanOrEqual(width);
			expect(box!.y).toBeGreaterThanOrEqual(initial!.height);
			await page.screenshot({ path: info.outputPath('navbar.png') });
			await page.keyboard.press('Escape');
			await expect(menu).toBeHidden();
			await expect(nav(page).getByRole('button', { name: /Действия с чатом/ })).toBeFocused();
			await expect(nav(page).getByRole('button', { name: /Действия с чатом/ })).not.toHaveCSS('box-shadow', 'none');
			await page.evaluate(() => { document.documentElement.dataset.compact = 'true'; });
			await expect(page.locator('.chat-page')).toHaveCSS('padding-top', '80px');
			await noOverflow(page);
			expect(fixture.unexpected).toEqual([]); expect(fixture.errors).toEqual([]);
		});
	}
}

test('landscape safe area keeps navigation controls and initial messages below the inset', async ({ page }, info) => {
	await page.setViewportSize({ width: 844, height: 390 });
	const fixture = await install(page, 'dark');
	const session = await page.context().newCDPSession(page);
	await session.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: 24, left: 32, right: 32, bottom: 16 } });
	await page.goto('/chat/a');
	await page.waitForLoadState('networkidle');
	await expect(nav(page)).toHaveCSS('padding-top', '30px');
	await expect(nav(page)).toHaveCSS('padding-left', '32px');
	await expect(nav(page)).toHaveCSS('height', '80px');
	await expect(page.locator('.chat-page')).toHaveCSS('padding-top', '104px');
	await page.locator('.chat-page').evaluate((element) => { element.scrollTop = 0; });
	expect(await page.locator('.chat-page__body').evaluate((element) => element.getBoundingClientRect().top)).toBeGreaterThanOrEqual(104);
	await nav(page).getByRole('button', { name: /Действия с чатом/ }).click();
	const menu = await nav(page).getByRole('group').boundingBox();
	expect(menu!.y).toBeGreaterThanOrEqual(80);
	expect(menu!.y + menu!.height).toBeLessThanOrEqual(390 - 16);
	await page.screenshot({ path: info.outputPath('safe-area.png') });
	await noOverflow(page);
	expect(fixture.unexpected).toEqual([]); expect(fixture.errors).toEqual([]);
});

test('mobile navigation, shared rename/delete dialogs, outside dismissal and unsaved chat', async ({ page }) => {
	await page.setViewportSize({ width: 390, height: 844 });
	const fixture = await install(page);
	await page.goto('/chat/a');
	await page.waitForLoadState('networkidle');
	await nav(page).getByRole('button', { name: 'Открыть историю' }).click();
	await expect(page.locator('.chat-sidebar')).toHaveClass(/chat-sidebar--open/);
	await page.locator('.chat-sidebar__mobile-close').click();
	await expect(page.locator('.chat-sidebar')).not.toHaveClass(/chat-sidebar--open/);
	await nav(page).getByRole('button', { name: /Действия с чатом/ }).click();
	await nav(page).getByRole('button', { name: 'Переименовать' }).click();
	await page.getByRole('dialog').getByRole('textbox').fill('Переименованный чат');
	await page.getByRole('button', { name: 'Сохранить', exact: true }).click();
	await expect(nav(page).getByRole('button', { name: 'Действия с чатом «Переименованный чат»' })).toBeVisible();
	await nav(page).getByRole('button', { name: /Действия с чатом/ }).click();
	await page.locator('.chat-page__body').click({ position: { x: 10, y: 120 } });
	await expect(nav(page).getByRole('group')).toBeHidden();
	await nav(page).getByRole('button', { name: 'Открыть историю' }).click();
	await page.getByRole('button', { name: 'Второй чат', exact: true }).click();
	await expect(nav(page).getByRole('button', { name: 'Действия с чатом «Второй чат»' })).toBeVisible();
	await nav(page).getByRole('button', { name: /Действия с чатом/ }).click();
	await nav(page).getByRole('button', { name: 'В корзину' }).click();
	await page.getByRole('button', { name: 'Переместить в корзину', exact: true }).click();
	await expect(page).toHaveURL(/\/chat\/a$/);
	await expect(nav(page)).toContainText('Переименованный чат');
	await nav(page).getByRole('button', { name: 'Новый чат', exact: true }).click();
	await expect(page).toHaveURL(/\/chat\/new$/);
	await expect(nav(page)).toContainText('Новый чат');
	await expect(nav(page).getByRole('button', { name: /Действия с чатом/ })).toHaveCount(0);
	await expect(nav(page).locator('svg')).toHaveCount(2);
	await expect(page.getByRole('textbox', { name: 'Введите запрос' })).toBeFocused();
	expect(fixture.creates()).toBe(0);
	await noOverflow(page);
	expect(fixture.unexpected).toEqual([]); expect(fixture.errors).toEqual([]);
});

for (const state of ['active', 'archived'] as const) {
	test(`mobile ${state} project chat reuses existing actions`, async ({ page }) => {
		await page.setViewportSize({ width: 390, height: 844 });
		const fixture = await install(page, 'dark', state);
		await page.goto('/chat/a');
		await page.waitForLoadState('networkidle');
		await expect(nav(page)).toContainText(longTitle);
		const prompt = page.getByRole('textbox', { name: 'Введите запрос' });
		if (state === 'archived') await expect(prompt).toBeDisabled();
		else await expect(prompt).toBeEnabled();
		await nav(page).getByRole('button', { name: /Действия с чатом/ }).click();
		await expect(nav(page).getByRole('group').getByRole('button')).toHaveCount(2);
		await expect(nav(page).getByRole('button', { name: 'Переименовать' })).toBeVisible();
		await expect(nav(page).getByRole('button', { name: 'В корзину' })).toBeVisible();
		await noOverflow(page);
		expect(fixture.unexpected).toEqual([]); expect(fixture.errors).toEqual([]);
	});
}

for (const width of [1025, 1440]) {
	test(`desktop ${width}px keeps sidebar menu and original chat spacing`, async ({ page }) => {
		await page.setViewportSize({ width, height: 900 });
		const fixture = await install(page, 'dark');
		await page.goto('/chat/a');
		await page.waitForLoadState('networkidle');
		await expect(nav(page)).toBeHidden();
		await expect(page.locator('.chat-page')).toHaveCSS('padding-top', '28px');
		await page.getByRole('button', { name: `Действия с чатом «${longTitle}»`, exact: true }).click();
		await expect(page.locator('.chat-sidebar').getByRole('button', { name: 'Переименовать' })).toBeVisible();
		await page.locator('.chat-sidebar').getByRole('button', { name: 'Переименовать' }).click();
		await expect(page.getByRole('dialog')).toBeVisible();
		await noOverflow(page);
		expect(fixture.unexpected).toEqual([]); expect(fixture.errors).toEqual([]);
	});
}
