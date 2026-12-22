import { expect, test } from '@playwright/test';
import { installMockApi } from './mockApi';

const routes = ['/chat/c1', '/projects/project-1', '/knowledge', '/settings', '/profile/usage'];

test('production assets load on direct nested routes and reload', async ({ page }) => {
	await installMockApi(page);
	const assetFailures: string[] = [];
	page.on('response', (response) => {
		if (/\/(?:assets\/|[^/]+\.(?:js|css)$)/.test(new URL(response.url()).pathname) &&
			(response.status() !== 200 || /text\/html/.test(response.headers()['content-type'] ?? ''))) {
			assetFailures.push(`${response.status()} ${response.url()}`);
		}
	});
	page.on('pageerror', (error) => assetFailures.push(error.message));

	for (const route of routes) {
		await page.goto(route);
		await expect(page.locator('#root')).not.toBeEmpty();
		if (route.startsWith('/chat/')) await expect(page.getByRole('textbox', { name: 'Введите запрос' })).toBeVisible();
		await page.reload();
		await expect(page.locator('#root')).not.toBeEmpty();
		if (route.startsWith('/chat/')) await expect(page.getByRole('textbox', { name: 'Введите запрос' })).toBeVisible();
	}
	await page.goBack();
	await expect(page.locator('#root')).not.toBeEmpty();
	await page.goForward();
	await expect(page.locator('#root')).not.toBeEmpty();
	await page.goto('/not/a/route');
	await expect(page).toHaveURL(/\/chat\/new$/);
	expect(assetFailures).toEqual([]);
});

test('unauthenticated nested route renders sign-in instead of a blank page', async ({ page }) => {
	await installMockApi(page, { authenticated: false });
	await page.goto('/projects/project-1');
	await expect(page.getByRole('button', { name: 'Войти', exact: true })).toBeVisible();
});
