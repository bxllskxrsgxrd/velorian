import type { AdminUser, AdminUsersResult, UserRole } from '../types/chat';
import { requestJson } from './httpClient';
import type { AdminActivityEvents, AdminActivityFilters, AdminPage, AdminUsageEvents, AdminUsageFilters, AdminUsageSummary, AdminUsageUsers } from '../types/adminAnalytics';
import type { AgentFilters, AgentPage, CursorPage, GenerationFilters, GenerationPage, SecurityFilters, SecurityPage, TimelinePage } from '../types/observability';

function diagnosticParams(filters: object) {
	const params = new URLSearchParams();
	for (const [key, value] of Object.entries(filters)) {
		if (value !== undefined && value !== '') params.set(key, String(value));
	}
	return params;
}
export function getAdminGenerations(filters: GenerationFilters & AdminPage) {
	return requestJson<GenerationPage>(`/admin/generation-runs?${diagnosticParams(filters)}`);
}
export function getAdminAgentActivity(filters: AgentFilters & CursorPage) {
	return requestJson<AgentPage>(`/admin/agent-activity?${diagnosticParams(filters)}`);
}
export function getAdminSecurity(filters: SecurityFilters & AdminPage) {
	return requestJson<SecurityPage>(`/admin/security?${diagnosticParams(filters)}`);
}
export function getGenerationTimeline(runId: string, pagination: CursorPage) {
	return requestJson<TimelinePage>(`/admin/generation-runs/${encodeURIComponent(runId)}/timeline?${diagnosticParams(pagination)}`);
}

function analyticsParams(filters: AdminActivityFilters & Partial<AdminUsageFilters>, pagination?: AdminPage) {
	const params = new URLSearchParams({ period: filters.period });
	if (filters.userId) params.set('userId', filters.userId);
	for (const key of ['provider', 'model', 'purpose', 'status', 'eventType'] as const) {
		const value = filters[key];
		if (value) params.set(key, value);
	}
	if (pagination) {
		params.set('page', String(pagination.page));
		params.set('pageSize', String(pagination.pageSize));
	}
	return params;
}

export function getAdminUsage(filters: AdminUsageFilters) {
	return requestJson<AdminUsageSummary>(`/admin/usage?${analyticsParams(filters)}`);
}
export function getAdminUsageUsers(filters: AdminUsageFilters & AdminPage) {
	return requestJson<AdminUsageUsers>(`/admin/usage/users?${analyticsParams(filters, filters)}`);
}
export function getAdminUsageEvents(filters: AdminUsageFilters & AdminPage) {
	return requestJson<AdminUsageEvents>(`/admin/usage/events?${analyticsParams(filters, filters)}`);
}
export function getAdminActivity(filters: AdminActivityFilters & AdminPage) {
	return requestJson<AdminActivityEvents>(`/admin/activity?${analyticsParams(filters, filters)}`);
}

export async function listAdminUsers({
	search = '',
	page = 1,
	pageSize = 20,
}: {
	search?: string;
	page?: number;
	pageSize?: number;
} = {}): Promise<AdminUsersResult> {
	const params = new URLSearchParams({ page: String(page), pageSize: String(pageSize) });
	if (search) params.set('search', search);
	return requestJson<AdminUsersResult>(`/admin/users?${params}`);
}

export async function updateAdminUserRole(userId: string, role: Extract<UserRole, 'user' | 'admin'>) {
	return requestJson<{ user: AdminUser; changed: boolean }>(`/admin/users/${encodeURIComponent(userId)}/role`, {
		method: 'PATCH',
		body: JSON.stringify({ role }),
	});
}
