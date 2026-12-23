import { expect, test } from '@playwright/test';
import { readFile } from 'node:fs/promises';

const runId = '20000000-0000-4000-8000-000000000001';
const date = '2026-12-20T10:00:00Z';
const file = { export_schema_version: 1, privacy: 'pseudonymized_not_anonymous', run: { id: 'id-1' },
	entries: [], completeness: { state: 'unknown', confirmed_event_loss: null } };

for (const mobile of [false, true]) {
	test(`${mobile ? 'mobile dark' : 'desktop light'}: owner download and safe explicit retry`, async ({ page }, info) => {
		await page.setViewportSize(mobile ? { width: 390, height: 844 } : { width: 1440, height: 1000 });
		await page.addInitScript((theme) => localStorage.setItem('velorian-theme', theme), mobile ? 'dark' : 'light');
		let posts = 0;
		const unexpected: string[] = [];
		await page.route('**/api/**', async (route) => {
			const request = route.request(), path = new URL(request.url()).pathname;
			if (!path.startsWith('/api/')) return route.continue();
			const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
			if (path === '/api/auth/me') return json({ user: { id: 'owner-synthetic', login: 'owner', email: 'synthetic@example.test', role: 'owner' } });
			if (path === '/api/config') return json({ attachmentLimits: { maxAttachments: 10, maxFileSize: 10485760, maxTotalSize: 26214400 }, aiModels: [], defaultAiModelId: null });
			if (path === '/api/auth/csrf') return json({ csrfToken: 'synthetic-csrf' });
			if (path === '/api/admin/generation-runs') return json({ runs: [], page: 1, pageSize: 1, total: 0, totalPages: 0 });
			if (path.endsWith('/timeline')) return json({ run: { id: runId, user_id: 'user-synthetic', conversation_id: 'chat-synthetic', status: 'completed',
				created_at: date, started_at: null, finished_at: null, provider: 'groq', model: 'gpt-oss-120b', error_code: null },
				entries: [], sources: {}, completeness: { state: 'unknown', confirmed_event_loss: null, reasons: ['best_effort'] }, snapshot_at: date,
				next_cursor: null, has_more: false, causal_order: true });
			if (path === `/api/admin/generation-runs/${runId}/diagnostics/export`) {
				expect(request.method()).toBe('POST');
				expect(request.headers()['x-csrf-token']).toBe('synthetic-csrf');
				posts += 1;
				if (mobile && posts === 1) return json({ error: { code: 'SECURITY_AUDIT_UNAVAILABLE' } }, 503);
				return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(file),
					headers: { 'Content-Disposition': 'attachment; filename="velorian-diagnostics.json"', 'Cache-Control': 'no-store' } });
			}
			unexpected.push(path); return json({ error: { code: 'UNEXPECTED_API' } }, 501);
		});
		const errors: string[] = [];
		page.on('pageerror', (error) => errors.push(error.message));
		await page.goto(`/admin/generations/${runId}`);
		await page.waitForLoadState('networkidle');
		const button = page.getByRole('button', { name: 'Экспорт диагностики', exact: true });
		await expect(button).toBeVisible();
		await expect(page.getByText(/локальными псевдонимами/)).toBeVisible();
		await page.screenshot({ path: info.outputPath('export.png'), fullPage: true });
		if (mobile) {
			await button.click();
			await expect(page.getByRole('alert')).toContainText('Не удалось подготовить экспорт');
			await expect(button).toBeEnabled();
		}
		const downloaded = page.waitForEvent('download');
		await button.click();
		const download = await downloaded;
		expect(download.suggestedFilename()).toBe('velorian-diagnostics.json');
		const path = await download.path();
		expect(path).not.toBeNull();
		const body = await readFile(path!, 'utf8');
		expect(JSON.parse(body)).toEqual(file);
		expect(body).not.toContain(runId);
		expect(posts).toBe(mobile ? 2 : 1);
		expect(unexpected).toEqual([]); expect(errors).toEqual([]);
	});
}
