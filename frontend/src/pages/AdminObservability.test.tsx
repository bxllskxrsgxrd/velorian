import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import App from '../App';
import { ApiError } from '../api/httpClient';
import { useAuthStore } from '../stores/authStore';

const api = vi.hoisted(() => ({ getAdminGenerations: vi.fn(), getAdminAgentActivity: vi.fn(), getAdminSecurity: vi.fn(), getGenerationTimeline: vi.fn() }));
const auth = vi.hoisted(() => ({ getCurrentUser: vi.fn(), getRuntimeConfig: vi.fn() }));
vi.mock('../api/adminApi', async (original) => ({ ...await original<typeof import('../api/adminApi')>(), ...api }));
vi.mock('../api/chatApi', async (original) => ({ ...await original<typeof import('../api/chatApi')>(), ...auth }));
vi.mock('./ChatPage', () => ({ ChatPage: () => <div>Новый чат</div> }));
vi.mock('../components/AppLayout/AppLayout', async () => ({ AppLayout: (await import('react-router-dom')).Outlet }));

const actor = { id: 'admin-1', login: 'operator', email: 'admin@example.test', role: 'admin' as const };
const run = { id: 'run-a', user: { id: 'u1', login: 'alice' }, createdAt: '2026-12-20T10:00:00Z', startedAt: null, finishedAt: null,
	provider: 'groq', model: 'gpt-oss-120b', status: 'completed', durationMs: null, errorCode: null,
	usage: { requestCount: 1, inputTokens: null, outputTokens: 7, cachedTokens: null, totalTokens: null, knownCostUsd: null, unknownCostCount: 1, unknownTokenCount: 1 } };
const runs = { runs: [run], page: 1, pageSize: 20, total: 21, totalPages: 2 };
const event = { event_id: 'event-1', event_type: 'CONTEXT_BUILD_FINISHED', schema_version: 1, category: 'agent', level: 'INFO', status: 'success',
	actor_type: 'agent', user_id: 'u1', actor_user_id: null, subject_user_id: null, correlation_id: null, request_id: 'request-1', generation_run_id: 'run-a',
	conversation_id: null, project_id: null, usage_event_id: null, parent_event_id: null, created_at: run.createdAt, recorded_at: null,
	duration_ms: 12, sequence: 90, error_code: null, app_version: null, instance_id: 'instance-1', metadata: { estimated_input_tokens: 300, prompt: 'PRIVATE_PROMPT' } };
const source = { state: 'available', truncated: false, records_read: 1, invalid_records: 0, legacy_records: 0, bytes_read: 512, files_read: 1 };
const entry = { id: 'event:event-1', kind: 'event', sources: ['jsonl'], link: 'direct_run', event, ordering_evidence: [] };
const timeline = { run: { id: run.id, user_id: 'u1', conversation_id: 'chat-1', diagnostic_correlation_id: null, origin_request_id: null,
	origin_instance_id: null, status: 'completed', created_at: run.createdAt, started_at: null, finished_at: null, provider: run.provider, model: run.model, error_code: null },
	entries: [entry], sources: { activity: source, ai_usage: source, jsonl: source }, completeness: { state: 'partial', confirmed_event_loss: null, reasons: ['missing_parent', 'read_limit'] },
	snapshot_at: run.createdAt, view_id: 'view-a', next_cursor: 'cursor-a', has_more: true, causal_order: true };

function mount(path = '/admin/generations') {
	const router = createMemoryRouter([{ path: '*', element: <App /> }], { initialEntries: [path] });
	return { router, ...render(<RouterProvider router={router} />) };
}
beforeEach(() => {
	vi.resetAllMocks();
	useAuthStore.setState({ user: null, isSessionLoading: true });
	auth.getCurrentUser.mockResolvedValue(actor);
	auth.getRuntimeConfig.mockResolvedValue(null);
	api.getAdminGenerations.mockResolvedValue(runs);
	api.getGenerationTimeline.mockResolvedValue(timeline);
	api.getAdminAgentActivity.mockResolvedValue({ events: [event], source, completeness: 'unknown', conflicts: 0, snapshot_at: run.createdAt, next_cursor: 'agent-next', has_more: true });
	api.getAdminSecurity.mockResolvedValue({ events: [{ id: 'security-1', eventType: 'security.authentication', actorType: 'anonymous', actorUserId: null,
		subjectUserId: null, status: 'denied', errorCode: 'INVALID_CREDENTIALS', createdAt: run.createdAt, source: 'security_audit', oldRole: null, newRole: null }], page: 1, pageSize: 20, total: 1, totalPages: 1 });
});

it.each(['admin', 'owner'] as const)('opens generation diagnostics for %s through real App routes', async (role) => {
	auth.getCurrentUser.mockResolvedValue({ ...actor, role });
	mount();
	expect(await screen.findByRole('link', { name: /run-a/ })).toHaveAttribute('href', '/admin/generations/run-a');
	expect(screen.getByText('alice')).toBeInTheDocument();
	expect(screen.getAllByText('Нет данных').length).toBeGreaterThan(0);
	fireEvent.click(screen.getByRole('link', { name: /run-a/ }));
	expect(await screen.findByRole('heading', { name: 'Generation Timeline' })).toBeInTheDocument();
	expect(await screen.findByText('Сборка контекста завершена')).toBeInTheDocument();
});

it.each(['/admin/generations', '/admin/generations/run-a', '/admin/agent-activity', '/admin/security'])('blocks user at %s before internal requests', async (path) => {
	auth.getCurrentUser.mockResolvedValue({ ...actor, role: 'user' });
	mount(path);
	expect(await screen.findByText('Новый чат')).toBeInTheDocument();
	for (const fn of Object.values(api)) expect(fn).not.toHaveBeenCalled();
});

it('sends generation filters to the server and resets pagination', async () => {
	mount();
	await screen.findByText('alice');
	fireEvent.click(screen.getByRole('button', { name: 'Вперёд' }));
	await waitFor(() => expect(api.getAdminGenerations).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 })));
	fireEvent.change(screen.getByRole('textbox', { name: 'Модель' }), { target: { value: 'gemini' } });
	await waitFor(() => expect(api.getAdminGenerations).toHaveBeenLastCalledWith(expect.objectContaining({ model: 'gemini', page: 1 })));
});

it('keeps server causal order, distinct attempts and provider usage separate from estimates', async () => {
	api.getGenerationTimeline.mockResolvedValue({ ...timeline, entries: [
		entry,
		{ ...entry, id: 'event:event-2', ordering_evidence: ['parent_event_id'], event: { ...event, event_id: 'event-2', event_type: 'AI_PROVIDER_ATTEMPT_FINISHED',
			parent_event_id: 'event-1', usage_event_id: 'attempt-full', sequence: 1, metadata: { attempt: 'full', ttft_ms: 25, input_tokens: 99 } } },
		{ ...entry, id: 'event:event-3', event: { ...event, event_id: 'event-3', event_type: 'AI_CALL_STARTED', usage_event_id: 'attempt-compact',
			sequence: 0, metadata: { attempt: 'compact' } } },
	] });
	mount('/admin/generations/run-a');
	await screen.findByText('Сборка контекста завершена');
	const items = within(screen.getByRole('list', { name: 'События генерации' })).getAllByRole('listitem');
	expect(items[0]).toHaveTextContent('Сборка контекста завершена');
	expect(items[1]).toHaveTextContent('AI-попытка завершена');
	expect(items[2]).toHaveTextContent('AI-вызов начат');
	expect(items[1]).toHaveTextContent('attempt-full');
	expect(items[2]).toHaveTextContent('attempt-compact');
	expect(screen.getByText('Оценка входных токенов')).toBeInTheDocument();
	expect(screen.getByText('Входные токены провайдера')).toBeInTheDocument();
	expect(screen.queryByText('PRIVATE_PROMPT')).not.toBeInTheDocument();
	expect(screen.getByText(/partial/)).toBeInTheDocument();
	expect(screen.getByText(/Потеря событий.*неизвестна/)).toBeInTheDocument();
});

it.each(['completed', 'stopped', 'failed'])('renders %s with nullable metrics and safe error code', async (status) => {
	api.getGenerationTimeline.mockResolvedValue({ ...timeline, run: { ...timeline.run, status, error_code: status === 'failed' ? 'AI_TIMEOUT' : null } });
	mount('/admin/generations/run-a');
	await screen.findByText('Сборка контекста завершена');
	expect(screen.getAllByText('Нет данных').length).toBeGreaterThan(0);
	if (status === 'failed') expect(screen.getByText('AI_TIMEOUT')).toBeInTheDocument();
});

it('invalidates an entire cursor chain on 409 and refreshes only on explicit action', async () => {
	api.getGenerationTimeline.mockResolvedValueOnce(timeline).mockRejectedValueOnce(new ApiError('TIMELINE_CHANGED', 409)).mockResolvedValue(timeline);
	mount('/admin/generations/run-a');
	await screen.findByText('Сборка контекста завершена');
	fireEvent.click(screen.getByRole('button', { name: 'Вперёд' }));
	expect(await screen.findByRole('alert')).toHaveTextContent('История изменилась');
	expect(screen.queryByText('Сборка контекста завершена')).not.toBeInTheDocument();
	expect(api.getGenerationTimeline).toHaveBeenCalledTimes(2);
	fireEvent.click(within(screen.getByRole('alert')).getByRole('button', { name: 'Повторить' }));
	await screen.findByText('Сборка контекста завершена');
	expect(api.getGenerationTimeline).toHaveBeenLastCalledWith('run-a', { pageSize: 50, cursor: undefined });
});

it.each([403, 404])('clears diagnostic content for HTTP %s', async (status) => {
	api.getGenerationTimeline.mockRejectedValue(new ApiError('DENIED', status));
	mount('/admin/generations/run-a');
	expect(await screen.findByRole('alert')).toHaveTextContent(status === 403 ? 'Нет доступа' : 'Генерация не найдена');
	expect(screen.queryByText('Сборка контекста завершена')).not.toBeInTheDocument();
});

it('ignores a late response from a previous run', async () => {
	let resolveOld!: (value: typeof timeline) => void;
	api.getGenerationTimeline.mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }))
		.mockResolvedValueOnce({ ...timeline, run: { ...timeline.run, id: 'run-b' }, entries: [] });
	const { router } = mount('/admin/generations/run-a');
	await waitFor(() => expect(api.getGenerationTimeline).toHaveBeenCalledTimes(1));
	await act(() => router.navigate('/admin/generations/run-b'));
	await screen.findByText('В доступном окне событий нет.');
	await act(async () => resolveOld(timeline));
	expect(screen.queryByText('Сборка контекста завершена')).not.toBeInTheDocument();
});

it('clears earlier diagnostics immediately when the authenticated account changes', async () => {
	mount('/admin/generations/run-a');
	await screen.findByText('Сборка контекста завершена');
	api.getGenerationTimeline.mockReturnValue(new Promise(() => {}));
	act(() => useAuthStore.getState().setUser({ ...actor, id: 'admin-2' }));
	expect(screen.queryByText('Сборка контекста завершена')).not.toBeInTheDocument();
	expect(screen.getAllByRole('status').length).toBeGreaterThan(0);
});

it('shows bounded agent history and server cursor pagination', async () => {
	mount('/admin/agent-activity');
	await screen.findByText('Сборка контекста завершена');
	expect(screen.getByText(/Ограниченное окно/)).toBeInTheDocument();
	fireEvent.click(screen.getByRole('button', { name: 'Вперёд' }));
	await waitFor(() => expect(api.getAdminAgentActivity).toHaveBeenLastCalledWith(expect.objectContaining({ cursor: 'agent-next' })));
});

it('renders canonical security fields with server filters and unknown actors', async () => {
	mount('/admin/security');
	await screen.findByText('Проверка учётных данных');
	expect(screen.getByText('INVALID_CREDENTIALS')).toBeInTheDocument();
	expect(screen.getAllByText('Неизвестен').length).toBeGreaterThan(0);
	fireEvent.change(screen.getByRole('textbox', { name: 'ID субъекта' }), { target: { value: 'subject-2' } });
	await waitFor(() => expect(api.getAdminSecurity).toHaveBeenLastCalledWith(expect.objectContaining({ subjectUserId: 'subject-2', page: 1 })));
});

it('supports empty lists and bounded explicit retry after an error', async () => {
	api.getAdminGenerations.mockRejectedValueOnce(new ApiError('SERVER_ERROR', 503)).mockResolvedValue({ ...runs, runs: [], total: 0, totalPages: 0 });
	mount();
	await screen.findByRole('alert');
	fireEvent.click(screen.getByRole('button', { name: 'Повторить' }));
	expect(await screen.findByText('Генерации не найдены.')).toBeInTheDocument();
});

it('drops diagnostic data if the parallel summary request reports revoked access', async () => {
	api.getAdminGenerations.mockRejectedValue(new ApiError('INSUFFICIENT_ROLE', 403));
	mount('/admin/generations/run-a');
	expect(await screen.findByRole('alert')).toHaveTextContent('Нет доступа');
	expect(screen.queryByText('Сборка контекста завершена')).not.toBeInTheDocument();
});

it('discards late list results after filters or pages change', async () => {
	let resolveOld!: (value: typeof runs) => void;
	api.getAdminGenerations.mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }))
		.mockResolvedValueOnce({ ...runs, runs: [{ ...run, id: 'filtered-run' }] });
	mount();
	await screen.findByRole('textbox', { name: 'Модель' });
	fireEvent.change(screen.getByRole('textbox', { name: 'Модель' }), { target: { value: 'filtered' } });
	await screen.findByRole('link', { name: 'filtered-run' });
	await act(async () => resolveOld(runs));
	expect(screen.queryByRole('link', { name: 'run-a' })).not.toBeInTheDocument();
	api.getAdminGenerations.mockResolvedValueOnce({ ...runs, page: 2, runs: [{ ...run, id: 'second-page' }] });
	fireEvent.click(screen.getByRole('button', { name: 'Вперёд' }));
	await screen.findByRole('link', { name: 'second-page' });
	expect(screen.queryByRole('link', { name: 'filtered-run' })).not.toBeInTheDocument();
});

it('resets cursor pagination on fast A → B → A navigation', async () => {
	const { router } = mount('/admin/generations/run-a');
	await screen.findByText('Сборка контекста завершена');
	fireEvent.click(screen.getByRole('button', { name: 'Вперёд' }));
	await waitFor(() => expect(api.getGenerationTimeline).toHaveBeenLastCalledWith('run-a', { cursor: 'cursor-a', pageSize: 50 }));
	await act(() => router.navigate('/admin/generations/run-b'));
	await waitFor(() => expect(api.getGenerationTimeline).toHaveBeenLastCalledWith('run-b', { cursor: undefined, pageSize: 50 }));
	await act(() => router.navigate('/admin/generations/run-a'));
	await waitFor(() => expect(api.getGenerationTimeline).toHaveBeenLastCalledWith('run-a', { cursor: undefined, pageSize: 50 }));
});

it('labels legacy final-context input_tokens as an estimate rather than provider usage', async () => {
	api.getGenerationTimeline.mockResolvedValue({ ...timeline, entries: [{ ...entry, event: { ...event, event_type: 'AI_FINAL_CONTEXT', metadata: { input_tokens: 300 } } }] });
	mount('/admin/generations/run-a');
	await screen.findByText('Контекст подготовлен');
	expect(screen.getByText('Оценка входных токенов')).toBeInTheDocument();
	expect(screen.queryByText('Входные токены провайдера')).not.toBeInTheDocument();
});

it('ignores a late 401 belonging to a previous authenticated account', async () => {
	let rejectOld!: (error: unknown) => void;
	api.getGenerationTimeline.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectOld = reject; })).mockResolvedValue(timeline);
	mount('/admin/generations/run-a');
	await waitFor(() => expect(api.getGenerationTimeline).toHaveBeenCalledTimes(1));
	act(() => useAuthStore.getState().setUser({ ...actor, id: 'admin-new' }));
	await screen.findByText('Сборка контекста завершена');
	await act(async () => rejectOld(new ApiError('AUTH_REQUIRED', 401)));
	expect(useAuthStore.getState().user?.id).toBe('admin-new');
	expect(screen.getByText('Сборка контекста завершена')).toBeInTheDocument();
});

it('does not let a previous page overwrite a later filter response', async () => {
	let resolvePage!: (value: typeof runs) => void;
	api.getAdminGenerations.mockResolvedValueOnce(runs).mockImplementationOnce(() => new Promise((resolve) => { resolvePage = resolve; }))
		.mockResolvedValueOnce({ ...runs, runs: [{ ...run, id: 'new-filter' }] });
	mount();
	await screen.findByText('alice');
	fireEvent.click(screen.getByRole('button', { name: 'Вперёд' }));
	await waitFor(() => expect(api.getAdminGenerations).toHaveBeenCalledTimes(2));
	fireEvent.change(screen.getByRole('textbox', { name: 'Модель' }), { target: { value: 'new' } });
	await screen.findByRole('link', { name: 'new-filter' });
	await act(async () => resolvePage({ ...runs, page: 2 }));
	expect(screen.queryByRole('link', { name: 'run-a' })).not.toBeInTheDocument();
	expect(screen.getByText('Страница 1 из 2')).toBeInTheDocument();
});

it('uses an observed run duration without deriving it from UTC timestamps', async () => {
	api.getGenerationTimeline.mockResolvedValue({ ...timeline, entries: [{ ...entry, event: { ...event, event_type: 'GENERATION_STATE_CHANGED', status: 'completed', duration_ms: null, metadata: { run_elapsed_ms: 123 } } }] });
	mount('/admin/generations/run-a');
	await screen.findByText('Изменение состояния генерации');
	expect(screen.getByText('123 мс')).toBeInTheDocument();
});
