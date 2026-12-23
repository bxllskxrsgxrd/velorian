import { expect, test, type Page } from '@playwright/test';

const uid = '10000000-0000-4000-8000-000000000001';
const runId = '20000000-0000-4000-8000-000000000001';
const now = '2026-12-20T10:00:00Z';
const user = { id: uid, login: 'alpha-diagnostic', email: 'synthetic@example.test', role: 'admin', createdAt: now };
const usage = { requestCount: 1, inputTokens: null, outputTokens: 7, cachedTokens: null, totalTokens: null, knownCostUsd: null, unknownCostCount: 1, unknownTokenCount: 1 };
const runs = Array.from({ length: 21 }, (_, i) => ({ id: `20000000-0000-4000-8000-${String(i + 1).padStart(12, '0')}`,
	user, createdAt: now, startedAt: now, finishedAt: i % 3 === 0 ? now : null, provider: 'groq', model: 'gpt-oss-120b',
	status: i === 0 ? 'stopped' : ['completed', 'stopped', 'failed'][i % 3], durationMs: null, errorCode: i % 3 === 2 ? 'AI_TIMEOUT' : null, usage }));
const source = { state: 'available', truncated: true, records_read: 20, invalid_records: 0, legacy_records: 0, bytes_read: 1024, files_read: 1 };
function event(type: string, index: number, fields = {}) {
	return { event_id: `30000000-0000-4000-8000-${String(index).padStart(12, '0')}`, event_type: type, schema_version: 1, category: 'agent', level: 'INFO', status: 'success',
		actor_type: 'agent', user_id: uid, actor_user_id: null, subject_user_id: null, correlation_id: null, request_id: null, generation_run_id: runId,
		conversation_id: null, project_id: null, usage_event_id: null, parent_event_id: null, created_at: now, recorded_at: null, duration_ms: null,
		sequence: index, error_code: null, app_version: null, instance_id: null, metadata: {}, ...fields };
}
const events = [event('CONTEXT_BUILD_FINISHED', 1, { metadata: { estimated_input_tokens: 300, selected_count: 2 } }),
	event('AI_FIRST_CONTENT', 2, { usage_event_id: '40000000-0000-4000-8000-000000000001', parent_event_id: '30000000-0000-4000-8000-000000000001', metadata: { ttft_ms: 25, attempt: 'full' } }),
	event('AI_PROVIDER_ATTEMPT_FINISHED', 3, { usage_event_id: '40000000-0000-4000-8000-000000000001', metadata: { attempt: 'full', input_tokens: 40 } }),
	event('CONTEXT_COMPACT_RETRY', 4, { metadata: { attempt: 'compact' } }), event('AI_CALL_STARTED', 5, { status: 'started', usage_event_id: '40000000-0000-4000-8000-000000000002', metadata: { attempt: 'compact' } }),
	event('RAG_RETRIEVAL_FINISHED', 6), event('MEMORY_EXTRACTION_FINISHED', 7), event('GENERATION_STOPPED', 8)];

async function install(page: Page) {
	const unexpected: string[] = [];
	let conflictSent = false;
	await page.route('**/api/**', async (route) => {
		const url = new URL(route.request().url());
		const path = url.pathname;
		if (!path.startsWith('/api/')) return route.continue();
		const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
		if (path === '/api/auth/me') return json({ user });
		if (path === '/api/config') return json({ attachmentLimits: { maxAttachments: 10, maxFileSize: 10485760, maxTotalSize: 26214400 }, aiModels: [], defaultAiModelId: null });
		if (path === '/api/admin/generation-runs') {
			const selected = runs.filter((run) => (!url.searchParams.get('runId') || run.id === url.searchParams.get('runId')) && (!url.searchParams.get('model') || run.model === url.searchParams.get('model')));
			const pageIndex = Number(url.searchParams.get('page') ?? 1), size = Number(url.searchParams.get('pageSize') ?? 20);
			return json({ runs: selected.slice((pageIndex - 1) * size, pageIndex * size), page: pageIndex, pageSize: size, total: selected.length, totalPages: Math.ceil(selected.length / size) });
		}
		if (path.endsWith('/timeline')) {
			if (url.searchParams.has('cursor') && !conflictSent) { conflictSent = true; return json({ error: { code: 'TIMELINE_CHANGED' } }, 409); }
			const second = url.searchParams.has('cursor');
			return json({ run: { id: runId, user_id: uid, conversation_id: '50000000-0000-4000-8000-000000000001', diagnostic_correlation_id: null, origin_request_id: null,
				origin_instance_id: null, status: 'stopped', created_at: now, started_at: now, finished_at: now, provider: 'groq', model: 'gpt-oss-120b', error_code: null },
				entries: (second ? events.slice(5) : events.slice(0, 5)).map((item) => ({ id: `event:${item.event_id}`, kind: 'event', sources: ['jsonl'], link: 'direct_run',
					event: item, ordering_evidence: item.parent_event_id ? ['parent_event_id'] : [] })), sources: { activity: source, ai_usage: source, jsonl: source },
				completeness: { state: 'partial', confirmed_event_loss: null, reasons: ['best_effort', 'read_limit'] }, snapshot_at: now, view_id: 'synthetic-view',
				next_cursor: second ? null : 'timeline-page-2', has_more: !second, causal_order: true });
		}
		if (path === '/api/admin/agent-activity') return json({ events, source, completeness: 'partial', conflicts: 0, snapshot_at: now, next_cursor: null, has_more: false });
		if (path === '/api/admin/security') return json({ events: [
			{ id: '60000000-0000-4000-8000-000000000001', eventType: 'security.authentication', actorType: 'anonymous', actorUserId: null, subjectUserId: null,
				status: 'denied', errorCode: 'INVALID_CREDENTIALS', createdAt: now, source: 'security_audit', oldRole: null, newRole: null },
			{ id: '60000000-0000-4000-8000-000000000002', eventType: 'admin.role_changed', actorType: 'user', actorUserId: uid, subjectUserId: uid,
				status: 'success', errorCode: null, createdAt: now, source: 'role_change_audit', oldRole: 'user', newRole: 'admin' },
		], page: 1, pageSize: 20, total: 2, totalPages: 1 });
		if (path === '/api/admin/activity') return json({ events: [{ id: 'activity-1', eventType: 'auth.login', resourceType: 'user', status: 'success', createdAt: now, user }], page: 1, pageSize: 20, total: 1, totalPages: 1 });
		if (path === '/api/admin/usage') return json({ period: '30d', from: null, totals: { ...usage, requestCount: 0, successCount: 0, errorCount: 0, cancelledCount: 0 }, models: [], purposes: [] });
		if (path === '/api/admin/usage/users') return json({ users: [], page: 1, pageSize: 20, total: 0, totalPages: 0 });
		if (path === '/api/admin/usage/events') return json({ events: [], page: 1, pageSize: 20, total: 0, totalPages: 0 });
		unexpected.push(path);
		return json({ error: { code: 'UNEXPECTED_MOCK_API' } }, 501);
	});
	return unexpected;
}

for (const viewport of [{ width: 1440, height: 1000 }, { width: 390, height: 844 }]) {
	for (const theme of ['light', 'dark']) {
		test(`${viewport.width}px ${theme}: navigation, pagination, timeline refresh and existing analytics`, async ({ page }, info) => {
			await page.setViewportSize(viewport);
			await page.addInitScript((value) => localStorage.setItem('velorian-theme', value), theme);
			const unexpected = await install(page);
			const errors: string[] = [];
			page.on('pageerror', (error) => errors.push(error.message));
			await page.goto('/admin/generations');
			await page.waitForLoadState('networkidle');
			await expect(page.getByRole('heading', { name: 'Генерации', exact: true })).toBeVisible();
			await expect(page.locator('html')).toHaveAttribute('data-theme', theme);
			await expect(page.getByRole('link', { name: runId, exact: true })).toBeVisible();
			expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
			await page.screenshot({ path: info.outputPath('generations.png') });
			await page.getByRole('button', { name: 'Вперёд', exact: true }).click();
			await expect(page.getByText('Страница 2 из 2')).toBeVisible();
			await page.getByRole('button', { name: 'Назад', exact: true }).click();
			await page.getByRole('textbox', { name: 'Модель', exact: true }).fill('absent');
			await expect(page.getByText('Генерации не найдены.')).toBeVisible();
			await page.getByRole('textbox', { name: 'Модель', exact: true }).fill('');
			await page.getByRole('link', { name: runId, exact: true }).click();
			await expect(page.getByText('Сборка контекста завершена', { exact: true })).toBeVisible();
			await expect(page.getByText('TTFT попытки', { exact: true })).toBeVisible();
			await expect(page.getByText(/Потеря событий: неизвестна/)).toBeVisible();
			await page.screenshot({ path: info.outputPath('timeline.png'), fullPage: true });
			expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
			await page.getByRole('button', { name: 'Вперёд', exact: true }).click();
			await expect(page.getByRole('alert')).toContainText('История изменилась');
			await page.getByRole('button', { name: 'Повторить', exact: true }).click();
			await expect(page.getByText('Сборка контекста завершена', { exact: true })).toBeVisible();
			await page.getByRole('button', { name: 'Вперёд', exact: true }).click();
			await expect(page.getByText('Генерация остановлена', { exact: true })).toBeVisible();
			await page.getByRole('button', { name: 'Действия агента', exact: true }).click();
			await expect(page.getByText(/Ограниченное окно технического журнала/)).toBeVisible();
			await expect(page.getByText('Поиск RAG завершён', { exact: true })).toBeVisible();
			await page.screenshot({ path: info.outputPath('agent.png'), fullPage: true });
			await page.getByRole('button', { name: 'Безопасность', exact: true }).click();
			await expect(page.getByText('INVALID_CREDENTIALS', { exact: true })).toBeVisible();
			await expect(page.getByRole('cell', { name: /Роль изменена/ })).toBeVisible();
			await page.screenshot({ path: info.outputPath('security.png'), fullPage: true });
			await page.getByRole('button', { name: 'Действия пользователей', exact: true }).click();
			await expect(page.getByText('Выполнен вход', { exact: true })).toBeVisible();
			await page.getByRole('button', { name: 'Использование AI', exact: true }).click();
			await expect(page.getByText('Использование моделей', { exact: true })).toBeVisible();
			expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
			expect(unexpected).toEqual([]);
			expect(errors).toEqual([]);
		});
	}
}
