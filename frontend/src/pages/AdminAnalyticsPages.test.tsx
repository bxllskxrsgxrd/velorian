import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import { ApiError } from '../api/httpClient';
import { RequireAdmin } from '../components/RoleGuard/RequireAdmin';
import type { AuthUser } from '../types/chat';
import { AdminUsagePage, AdminActivityPage } from './AdminAnalyticsPages';
import { useAuthStore } from '../stores/authStore';

const api = vi.hoisted(() => ({ getAdminUsage: vi.fn(), getAdminUsageUsers: vi.fn(), getAdminUsageEvents: vi.fn(), getAdminActivity: vi.fn() }));
vi.mock('../api/adminApi', () => api);
const totals = { requestCount: 2, successCount: 1, errorCount: 1, cancelledCount: 0, inputTokens: null,
	outputTokens: 4, cachedTokens: null, totalTokens: null, knownCostUsd: '0.00100000', unknownCostCount: 1, unknownTokenCount: 1 };
const user = { id: 'u1', login: 'alice', email: 'a@example.com', role: 'user' as const, createdAt: '2026-01-01T00:00:00Z' };
const summary = { period: '30d', from: null, totals, models: [{ provider: 'groq', model: 'm', requestCount: 2, totalTokens: null, knownCostUsd: '0.00100000', unknownCostCount: 1 }], purposes: [{ purpose: 'chat', requestCount: 2, totalTokens: null, knownCostUsd: '0.00100000', unknownCostCount: 1 }] };
const events = { events: [{ id: 'e1', createdAt: '2026-01-01T00:00:00Z', provider: 'groq', model: 'm', purpose: 'chat', taskType: 'chat', status: 'success', inputTokens: null, outputTokens: 4, cachedTokens: null, totalTokens: null, estimatedCostUsd: null, latencyMs: 1, user }], page: 1, pageSize: 20, total: 21, totalPages: 2 };
function mount(path: string, role: AuthUser['role'] = 'admin') {
	const actor: AuthUser = { ...user, id: 'actor', role };
	const guarded = (page: React.ReactNode) => <RequireAdmin user={actor}>{page}</RequireAdmin>;
	const router = createMemoryRouter([
		{ path: '/admin/usage', element: guarded(<AdminUsagePage />) },
		{ path: '/admin/activity', element: guarded(<AdminActivityPage />) },
		{ path: '/admin/users/:userId/usage', element: guarded(<AdminUsagePage />) },
		{ path: '/admin/users/:userId/activity', element: guarded(<AdminActivityPage />) },
		{ path: '/admin/users', element: <div>Список пользователей</div> },
		{ path: '/chat/new', element: <div>Новый чат</div> },
	], { initialEntries: [path] });
	return { router, ...render(<RouterProvider router={router} />) };
}
beforeEach(() => {
	vi.clearAllMocks();
	api.getAdminUsage.mockResolvedValue(summary);
	api.getAdminUsageUsers.mockResolvedValue({ users: [{ user, totals }], page: 1, pageSize: 20, total: 1, totalPages: 1 });
	api.getAdminUsageEvents.mockResolvedValue(events);
	api.getAdminActivity.mockResolvedValue({ ...events, events: [{ id: 'a1', eventType: 'auth.login', resourceType: 'user', status: 'success', createdAt: '2026-01-01T00:00:00Z', user }] });
});
it.each(['admin','owner'] as const)('loads all-scope analytics for %s', async (role) => {
	mount('/admin/usage', role);
	expect(await screen.findByText('Использование моделей')).toBeInTheDocument();
	expect(api.getAdminUsage).toHaveBeenCalledWith(expect.objectContaining({ period: '30d' }));
	expect(api.getAdminUsageUsers).toHaveBeenCalled();
	expect(screen.getAllByText('Нет данных').length).toBeGreaterThan(0);
	expect(screen.getByText(/1 выз. без данных о стоимости/)).toBeInTheDocument();
	expect(screen.getAllByRole('link', { name: /Аналитика alice/ })[0]).toHaveAttribute('href', '/admin/users/u1/usage');
});
it('blocks a regular user before any request', async () => {
	mount('/admin/usage','user');
	expect(await screen.findByText('Новый чат')).toBeInTheDocument();
	expect(api.getAdminUsage).not.toHaveBeenCalled();
});
it('sends scoped filters, resets page, and switches between pages', async () => {
	const { router } = mount('/admin/users/u1/usage');
	await screen.findByText('Использование моделей');
	expect(api.getAdminUsage).toHaveBeenCalledWith(expect.objectContaining({ userId: 'u1' }));
	expect(api.getAdminUsageUsers).not.toHaveBeenCalled();
	fireEvent.click(screen.getByRole('button', { name: 'Вперёд' }));
	await waitFor(() => expect(api.getAdminUsageEvents).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2, userId: 'u1' })));
	fireEvent.click(screen.getByRole('button', { name: 'Фильтр по статусу' }));
	fireEvent.click(screen.getByRole('option', { name: 'Ошибка' }));
	await waitFor(() => expect(api.getAdminUsageEvents).toHaveBeenLastCalledWith(expect.objectContaining({ page: 1, status: 'error', userId: 'u1' })));
	fireEvent.click(screen.getByRole('link', { name: 'Активность пользователя' }));
	await waitFor(() => expect(api.getAdminActivity).toHaveBeenCalledWith(expect.objectContaining({ userId: 'u1' })));
	expect(router.state.location.pathname).toBe('/admin/users/u1/activity');
});
it('shows empty and 404 without falling back to all users', async () => {
	api.getAdminUsage.mockRejectedValue(new ApiError('USER_NOT_FOUND',404));
	api.getAdminUsageEvents.mockRejectedValue(new ApiError('USER_NOT_FOUND',404));
	mount('/admin/users/missing/usage');
	expect(await screen.findByRole('alert')).toHaveTextContent('Пользователь не найден');
	expect(api.getAdminUsage).toHaveBeenCalledWith(expect.objectContaining({ userId: 'missing' }));
	expect(api.getAdminUsageUsers).not.toHaveBeenCalled();
});
it('discards old user response after route change and clears forbidden data', async () => {
	let resolveOld!: (value: typeof summary) => void;
	api.getAdminUsage.mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }));
	const { router } = mount('/admin/users/u1/usage');
	await router.navigate('/admin/users/u2/usage');
	api.getAdminUsage.mockRejectedValueOnce(new ApiError('INSUFFICIENT_ROLE',403));
	resolveOld(summary);
	await waitFor(() => expect(api.getAdminUsage).toHaveBeenCalledWith(expect.objectContaining({ userId: 'u2' })));
	expect(screen.queryByText('Использование моделей')).not.toBeInTheDocument();
});
it('loads activity with server filters and pagination', async () => {
	mount('/admin/activity');
	expect(await screen.findByText('Выполнен вход')).toBeInTheDocument();
	fireEvent.click(screen.getByRole('button', { name: 'Фильтр по типу действия' }));
	fireEvent.click(screen.getByRole('option', { name: 'Выполнен вход' }));
	await waitFor(() => expect(api.getAdminActivity).toHaveBeenLastCalledWith(expect.objectContaining({ eventType: 'auth.login', page: 1 })));
	fireEvent.click(within(screen.getByLabelText('Пагинация')).getByRole('button', { name: 'Вперёд' }));
	await waitFor(() => expect(api.getAdminActivity).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 })));
});
it('sends provider, model, purpose and period to each usage view and resets pagination', async () => {
	mount('/admin/usage');
	await screen.findByText('Использование моделей');
	fireEvent.click(within(screen.getByText('История AI-запросов').closest('section')!).getByRole('button', { name: 'Вперёд' }));
	await waitFor(() => expect(api.getAdminUsageEvents).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 })));
	for (const [label, value] of [['Провайдер', 'groq'], ['Модель', 'm'], ['Тип запроса', 'chat']]) {
		fireEvent.change(screen.getByRole('textbox', { name: label }), { target: { value } });
	}
	await waitFor(() => expect(api.getAdminUsage).toHaveBeenLastCalledWith(expect.objectContaining({ provider: 'groq', model: 'm', purpose: 'chat' })));
	await waitFor(() => expect(api.getAdminUsageEvents).toHaveBeenLastCalledWith(expect.objectContaining({ provider: 'groq', model: 'm', purpose: 'chat', page: 1 })));
	fireEvent.click(screen.getByRole('button', { name: 'Период статистики' }));
	fireEvent.click(screen.getByRole('option', { name: 'Всё время' }));
	await waitFor(() => expect(api.getAdminUsageUsers).toHaveBeenLastCalledWith(expect.objectContaining({ period: 'all', page: 1 })));
});
it('shows empty activity and handles 401 and 403 without retained results', async () => {
	api.getAdminActivity.mockResolvedValueOnce({ events: [], page: 1, pageSize: 20, total: 0, totalPages: 0 });
	const view = mount('/admin/activity');
	expect(await screen.findByText('За выбранный период событий нет.')).toBeInTheDocument();
	view.unmount();
	api.getAdminActivity.mockRejectedValueOnce(new ApiError('AUTH_REQUIRED',401));
	mount('/admin/activity');
	expect(await screen.findByRole('alert')).toHaveTextContent('Не удалось загрузить данные.');
});
it('removes administrative view when the server revokes access', async () => {
	api.getAdminActivity.mockRejectedValueOnce(new ApiError('INSUFFICIENT_ROLE', 403));
	const { router } = mount('/admin/activity');
	await waitFor(() => expect(router.state.location.pathname).toBe('/chat/new'));
	expect(screen.queryByText('Выполнен вход')).not.toBeInTheDocument();
});
it('keeps loading for a new filter when its old response arrives late', async () => {
	let resolveOld!: (value: typeof summary) => void;
	let resolveNew!: (value: typeof summary) => void;
	api.getAdminUsage.mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }))
		.mockImplementationOnce(() => new Promise((resolve) => { resolveNew = resolve; }));
	mount('/admin/usage');
	fireEvent.change(screen.getByRole('textbox', { name: 'Провайдер' }), { target: { value: 'gemini' } });
	await waitFor(() => expect(api.getAdminUsage).toHaveBeenCalledTimes(2));
	resolveOld(summary);
	expect(screen.queryByText('Использование моделей')).not.toBeInTheDocument();
	resolveNew({ ...summary, models: [{ ...summary.models[0], provider: 'gemini', model: 'new' }] });
	expect(await screen.findByText('new')).toBeInTheDocument();
	expect(within(screen.getByText('Использование моделей').closest('section')!).queryByText('m')).not.toBeInTheDocument();
});
it('shows an empty selected account without fetching other users', async () => {
	api.getAdminUsage.mockResolvedValue({ ...summary, models: [], purposes: [], totals: { ...totals, requestCount: 0, knownCostUsd: null } });
	api.getAdminUsageEvents.mockResolvedValue({ events: [], page: 1, pageSize: 20, total: 0, totalPages: 0 });
	mount('/admin/users/u1/usage');
	expect(await screen.findByText('Вызовов нет.')).toBeInTheDocument();
	expect(screen.getByText('AI-запросы не найдены.')).toBeInTheDocument();
	expect(api.getAdminUsageUsers).not.toHaveBeenCalled();
});

it('clears reused user activity when the signed-in account changes', async () => {
	useAuthStore.getState().setUser({ ...user, id: 'admin-a', role: 'admin' });
	mount('/admin/activity');
	await screen.findByText('Выполнен вход');
	api.getAdminActivity.mockReturnValue(new Promise(() => {}));
	act(() => useAuthStore.getState().setUser({ ...user, id: 'admin-b', role: 'admin' }));
	expect(screen.queryByText('Выполнен вход')).not.toBeInTheDocument();
});
