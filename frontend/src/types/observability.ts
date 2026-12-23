import type { AdminPage } from './adminAnalytics';
import type { ProfilePeriod, ProfileUsageTotals } from './profile';

export type RunStatus = 'queued' | 'running' | 'completed' | 'failed' | 'stopped' | 'interrupted';
export type GenerationUsage = Omit<ProfileUsageTotals, 'successCount' | 'errorCount' | 'cancelledCount'>;
export type AdminGeneration = {
	id: string; user: { id: string; login: string } | null; createdAt: string; startedAt: string | null; finishedAt: string | null;
	provider: string | null; model: string | null; status: RunStatus; durationMs: number | null; errorCode: string | null; usage: GenerationUsage;
};
export type GenerationFilters = { period: ProfilePeriod; userId?: string; runId?: string; provider?: string; model?: string; status?: RunStatus | '' };
export type GenerationPage = AdminPage & { runs: AdminGeneration[]; total: number; totalPages: number };
export type DiagnosticEvent = {
	event_id: string; event_type: string; schema_version: 1; category: 'user' | 'agent' | 'security' | 'system'; level: string; status: string | null;
	actor_type: string; user_id: string | null; actor_user_id: string | null; subject_user_id: string | null; correlation_id: string | null;
	request_id: string | null; generation_run_id: string | null; conversation_id: string | null; project_id: string | null; usage_event_id: string | null;
	parent_event_id: string | null; created_at: string; recorded_at: string | null; duration_ms: number | null; sequence: number | null;
	error_code: string | null; app_version: string | null; instance_id: string | null; metadata: Record<string, unknown>;
};
export type SourceInfo = { state: 'available' | 'partial' | 'missing' | 'unavailable'; truncated: boolean; records_read: number; invalid_records: number; legacy_records: number; bytes_read: number; files_read: number };
export type AgentFilters = { period: ProfilePeriod; userId?: string; eventType?: string; status?: string };
export type CursorPage = { pageSize: number; cursor?: string };
export type AgentPage = { events: DiagnosticEvent[]; source: SourceInfo; completeness: 'unknown' | 'partial'; conflicts: number; snapshot_at: string; next_cursor: string | null; has_more: boolean };
export type SecurityFilters = { period: ProfilePeriod; actorUserId?: string; subjectUserId?: string; eventType?: string; status?: string };
export type SecurityEvent = {
	id: string; eventType: string; actorType: string | null; actorUserId: string | null; subjectUserId: string | null;
	status: 'success' | 'denied'; errorCode: string | null; createdAt: string; source: 'security_audit' | 'role_change_audit'; oldRole: string | null; newRole: string | null;
};
export type SecurityPage = AdminPage & { events: SecurityEvent[]; total: number; totalPages: number };
export type TimelineEntry = { id: string; kind: 'event' | 'usage_receipt'; sources: ('activity' | 'ai_usage' | 'jsonl')[];
	link: 'direct_run' | 'operation_root'; event: DiagnosticEvent; ordering_evidence: ('parent_event_id' | 'local_sequence')[] };
export type TimelinePage = {
	run: { id: string; user_id: string; conversation_id: string; diagnostic_correlation_id: string | null; origin_request_id: string | null; origin_instance_id: string | null;
		status: RunStatus; created_at: string; started_at: string | null; finished_at: string | null; provider: string | null; model: string | null; error_code: string | null };
	entries: TimelineEntry[]; sources: Record<'activity' | 'ai_usage' | 'jsonl', SourceInfo>;
	completeness: { state: 'unknown' | 'partial'; confirmed_event_loss: boolean | null; reasons: string[] };
	snapshot_at: string; view_id: string; next_cursor: string | null; has_more: boolean; causal_order: boolean;
};
