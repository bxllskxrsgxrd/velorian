import { beforeEach, expect, it, vi } from 'vitest';
import { getAdminActivity, getAdminAgentActivity, getAdminGenerations, getAdminSecurity, getGenerationTimeline, getAdminUsage, getAdminUsageEvents, getAdminUsageUsers } from './adminApi';

const requestJson = vi.hoisted(() => vi.fn());
vi.mock('./httpClient', () => ({ requestJson }));
beforeEach(() => requestJson.mockReset().mockResolvedValue({}));

it('uses the four admin contracts with exact server filters and page fields', async () => {
	const filters = { period: '7d' as const, userId: 'a/b', provider: 'groq', model: 'm', purpose: 'chat', status: 'error' as const, page: 2, pageSize: 20 };
	await getAdminUsage(filters);
	await getAdminUsageUsers(filters);
	await getAdminUsageEvents(filters);
	await getAdminActivity({ period: 'all', userId: 'a/b', eventType: 'auth.login', page: 3, pageSize: 100 });
	const urls = requestJson.mock.calls.map(([url]) => new URL(url, 'https://example.test'));
	expect(urls.map((url) => url.pathname)).toEqual(['/admin/usage', '/admin/usage/users', '/admin/usage/events', '/admin/activity']);
	for (const url of urls.slice(0, 3)) {
		expect(url.searchParams.get('userId')).toBe('a/b');
		expect(url.searchParams.get('provider')).toBe('groq');
		expect(url.searchParams.get('model')).toBe('m');
		expect(url.searchParams.get('purpose')).toBe('chat');
		expect(url.searchParams.get('status')).toBe('error');
	}
	expect(urls[1].searchParams.get('page')).toBe('2');
	expect(urls[2].searchParams.get('pageSize')).toBe('20');
	expect(urls[3].searchParams.get('eventType')).toBe('auth.login');
	expect(urls[3].searchParams.get('pageSize')).toBe('100');
});

it('encodes diagnostic identities and sends only bounded server pagination parameters', async () => {
	await getAdminGenerations({ period: 'all', userId: 'target', provider: 'groq', status: 'stopped', page: 2, pageSize: 20 });
	await getAdminAgentActivity({ period: '7d', eventType: 'AI_FIRST_CONTENT', pageSize: 20, cursor: 'a+/=' });
	await getAdminSecurity({ period: '30d', actorUserId: 'actor', subjectUserId: 'subject', status: 'denied', page: 3, pageSize: 20 });
	await getGenerationTimeline('a/b', { pageSize: 50, cursor: 'a+/=' });
	const urls = requestJson.mock.calls.map(([url]) => new URL(url, 'https://example.test'));
	expect(urls.map((url) => url.pathname)).toEqual(['/admin/generation-runs', '/admin/agent-activity', '/admin/security', '/admin/generation-runs/a%2Fb/timeline']);
	expect(urls[0].searchParams.get('page')).toBe('2');
	expect(urls[0].searchParams.get('status')).toBe('stopped');
	expect(urls[1].searchParams.get('cursor')).toBe('a+/=');
	expect(urls[2].searchParams.get('subjectUserId')).toBe('subject');
	expect(urls[3].searchParams.get('pageSize')).toBe('50');
});
