import type { AdminUser } from './chat';
import type { PaginatedResult, ProfileActivityEvent, ProfilePeriod, ProfileUsageEvent, ProfileUsageSummary, ProfileUsageTotals, UsageStatus } from './profile';

export type AdminUsageFilters = {
	period: ProfilePeriod;
	userId?: string;
	provider?: string;
	model?: string;
	purpose?: string;
	status?: UsageStatus | '';
};
export type AdminActivityFilters = { period: ProfilePeriod; userId?: string; eventType?: string };
export type AdminPage = { page: number; pageSize: number };
export type AdminUsageSummary = ProfileUsageSummary;
export type AdminUsageUsers = Omit<PaginatedResult<never>, 'events'> & { users: Array<{ user: AdminUser | null; totals: ProfileUsageTotals }> };
export type AdminUsageEvents = PaginatedResult<ProfileUsageEvent & { user: AdminUser | null }>;
export type AdminActivityEvents = PaginatedResult<ProfileActivityEvent & { user: AdminUser | null }>;
