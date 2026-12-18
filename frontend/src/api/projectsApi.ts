import { apiFetch, requestJson } from './httpClient';

export type Project = {
	id: string;
	name: string;
	createdAt: string;
	updatedAt: string;
	archivedAt: string | null;
};

export type ProjectsPage = {
	projects: Project[];
	page: number;
	pageSize: number;
	total: number;
	totalPages: number;
};

export function listProjects(options: { archived?: boolean; page?: number; pageSize?: number; signal?: AbortSignal } = {}): Promise<ProjectsPage> {
	const query = new URLSearchParams({
		archived: String(options.archived ?? false),
		page: String(options.page ?? 1),
		pageSize: String(options.pageSize ?? 20),
	});
	return requestJson<ProjectsPage>(`/projects?${query}`, { signal: options.signal });
}

export async function getProject(id: string, signal?: AbortSignal): Promise<Project> {
	return (await requestJson<{ project: Project }>(`/projects/${encodeURIComponent(id)}`, { signal })).project;
}

export async function createProject(name: string, signal?: AbortSignal): Promise<Project> {
	return (await requestJson<{ project: Project }>('/projects', {
		method: 'POST', body: JSON.stringify({ name }), signal,
	})).project;
}

export async function renameProject(id: string, name: string, signal?: AbortSignal): Promise<Project> {
	return (await requestJson<{ project: Project }>(`/projects/${encodeURIComponent(id)}`, {
		method: 'PATCH', body: JSON.stringify({ name }), signal,
	})).project;
}

export async function archiveProject(id: string, signal?: AbortSignal): Promise<Project> {
	return (await requestJson<{ project: Project }>(`/projects/${encodeURIComponent(id)}/archive`, {
		method: 'POST', signal,
	})).project;
}

export async function restoreProject(id: string, signal?: AbortSignal): Promise<Project> {
	return (await requestJson<{ project: Project }>(`/projects/${encodeURIComponent(id)}/restore`, {
		method: 'POST', signal,
	})).project;
}

export async function deleteProject(id: string, signal?: AbortSignal): Promise<void> {
	await apiFetch(`/projects/${encodeURIComponent(id)}`, { method: 'DELETE', signal });
}
