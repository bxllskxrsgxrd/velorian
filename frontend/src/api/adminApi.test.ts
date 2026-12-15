import { beforeEach, expect, it, vi } from 'vitest';
import { getAdminActivity, getAdminUsage, getAdminUsageEvents, getAdminUsageUsers } from './adminApi';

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
