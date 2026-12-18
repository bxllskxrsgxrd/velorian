import { beforeEach, expect, it, vi } from 'vitest';
import { archiveProject, createProject, deleteProject, getProject, listProjects, renameProject, restoreProject } from './projectsApi';

const http = vi.hoisted(() => ({ requestJson: vi.fn(), apiFetch: vi.fn() }));
vi.mock('./httpClient', () => http);
beforeEach(() => {
	http.requestJson.mockReset().mockResolvedValue({ project: { id: 'one' }, projects: [], page: 1 });
	http.apiFetch.mockReset().mockResolvedValue({ status: 204 });
});

it('uses the exact Projects URLs, payloads, and page parameters', async () => {
	const controller = new AbortController();
	await listProjects({ archived: true, page: 3, pageSize: 20, signal: controller.signal });
	await getProject('a/b', controller.signal);
	await createProject('Проект 😀');
	await renameProject('a/b', 'Новое имя');
	await archiveProject('a/b');
	await restoreProject('a/b');
	await deleteProject('a/b');

	const calls = http.requestJson.mock.calls;
	const url = new URL(calls[0][0], 'https://test.local');
	expect(url.pathname).toBe('/projects');
	expect(Object.fromEntries(url.searchParams)).toEqual({ archived: 'true', page: '3', pageSize: '20' });
	expect(calls[0][1].signal).toBe(controller.signal);
	expect(calls[1]).toEqual(['/projects/a%2Fb', { signal: controller.signal }]);
	expect(calls[2]).toEqual(['/projects', { method: 'POST', body: JSON.stringify({ name: 'Проект 😀' }), signal: undefined }]);
	expect(calls[3]).toEqual(['/projects/a%2Fb', { method: 'PATCH', body: JSON.stringify({ name: 'Новое имя' }), signal: undefined }]);
	expect(calls[4][0]).toBe('/projects/a%2Fb/archive');
	expect(calls[5][0]).toBe('/projects/a%2Fb/restore');
	expect(http.apiFetch).toHaveBeenCalledWith('/projects/a%2Fb', { method: 'DELETE', signal: undefined });
});

it('returns the nested project and paginated response without reshaping fields', async () => {
	const project = { id: 'one', name: 'Тест', createdAt: '2026-01-01T00:00:00+00:00', updatedAt: '2026-01-01T00:00:00+00:00', archivedAt: null };
	http.requestJson.mockResolvedValueOnce({ projects: [project], page: 1, pageSize: 20, total: 1, totalPages: 1 }).mockResolvedValueOnce({ project });
	expect(await listProjects()).toEqual({ projects: [project], page: 1, pageSize: 20, total: 1, totalPages: 1 });
	expect(await getProject('one')).toEqual(project);
});
