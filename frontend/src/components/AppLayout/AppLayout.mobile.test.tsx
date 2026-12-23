import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createMemoryRouter, Link, RouterProvider, useLocation } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import { AppLayout } from './AppLayout';
import { useConversationsStore } from '../../stores/conversationsStore';
import { useSidebarStore } from '../../stores/sidebarStore';
import { useUiStore } from '../../stores/uiStore';

const api = vi.hoisted(() => ({ listConversations: vi.fn(), renameConversation: vi.fn(), deleteConversation: vi.fn() }));
vi.mock('../../api/chatApi', async (original) => ({ ...await original<typeof import('../../api/chatApi')>(), ...api }));
vi.mock('../../api/projectsApi', async (original) => ({ ...await original<typeof import('../../api/projectsApi')>(), listProjects: vi.fn().mockResolvedValue({ projects: [], page: 1, totalPages: 0 }) }));
const a = { id: 'a', title: 'Чат A', createdAt: '', updatedAt: '' };
const b = { ...a, id: 'b', title: 'Чат B' };
const project = { ...a, id: 'p', title: 'Проектный чат', projectId: 'project' };

function Probe() {
	return <main><output>{useLocation().pathname}</output><Link to="/chat/b">Открыть B</Link><Link to="/chat/p">Открыть проектный чат</Link></main>;
}
function mount(path = '/chat/a') {
	const router = createMemoryRouter([{ element: <AppLayout user={{ id: 'user', email: 'synthetic@example.test', login: 'user', role: 'user' }} onLogout={vi.fn()} />, children: [
		{ path: '/chat/:chatId', element: <Probe /> }, { path: '/knowledge', element: <Probe /> },
	] }], { initialEntries: [path] });
	return { router, ...render(<RouterProvider router={router} />) };
}
const navbar = () => screen.getByRole('navigation', { name: 'Навигация чата' });
beforeEach(() => {
	vi.clearAllMocks();
	useConversationsStore.getState().setConversations([a, b, project]);
	useSidebarStore.setState({ conversationMenuId: null, isAccountOpen: false, dialog: null });
	useUiStore.setState({ isSidebarOpen: false, isSidebarCollapsed: false });
	api.listConversations.mockResolvedValue([a, b]);
	api.renameConversation.mockImplementation(async (id, title) => ({ ...a, id, title }));
	api.deleteConversation.mockResolvedValue(undefined);
});

it('provides sidebar toggle and the existing new-chat navigation', async () => {
	mount();
	const nav = await screen.findByRole('navigation', { name: 'Навигация чата' });
	fireEvent.click(within(nav).getByRole('button', { name: 'Открыть историю' }));
	expect(useUiStore.getState().isSidebarOpen).toBe(true);
	fireEvent.click(within(nav).getByRole('button', { name: 'Закрыть историю' }));
	expect(useUiStore.getState().isSidebarOpen).toBe(false);
	fireEvent.click(within(nav).getByRole('button', { name: 'Новый чат' }));
	await screen.findByText('/chat/new');
	expect(within(navbar()).getByText('Новый чат')).toBeInTheDocument();
	expect(within(navbar()).queryByRole('button', { name: /Действия/ })).not.toBeInTheDocument();
});

it('uses the sidebar rename/delete dialogs from the navbar menu', async () => {
	mount();
	fireEvent.click(await within(navbar()).findByRole('button', { name: 'Действия с чатом «Чат A»' }));
	const menu = within(navbar()).getByRole('group', { name: 'Действия с текущим чатом' });
	fireEvent.click(within(menu).getByRole('button', { name: 'Переименовать' }));
	expect(within(navbar()).queryByRole('group')).not.toBeInTheDocument();
	fireEvent.change(screen.getByDisplayValue('Чат A'), { target: { value: 'Переименован' } });
	fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }));
	await within(navbar()).findByRole('button', { name: 'Действия с чатом «Переименован»' });
	expect(api.renameConversation).toHaveBeenCalledWith('a', 'Переименован');
	fireEvent.click(within(navbar()).getByRole('button', { name: /Действия/ }));
	fireEvent.click(within(navbar()).getByRole('button', { name: 'В корзину' }));
	fireEvent.click(screen.getByRole('button', { name: 'Переместить в корзину' }));
	await waitFor(() => expect(api.deleteConversation).toHaveBeenCalledWith('a'));
});

it('closes on Escape and outside click, returning keyboard focus to the title', async () => {
	mount();
	const trigger = await within(navbar()).findByRole('button', { name: /Действия/ });
	fireEvent.click(trigger);
	await within(navbar()).findByRole('group');
	fireEvent.keyDown(document, { key: 'Escape' });
	expect(trigger).toHaveFocus();
	expect(within(navbar()).queryByRole('group')).not.toBeInTheDocument();
	fireEvent.click(trigger);
	fireEvent.mouseDown(screen.getByRole('main'));
	expect(within(navbar()).queryByRole('group')).not.toBeInTheDocument();
});

it('updates the title and clears the previous menu when changing chats', async () => {
	const { router } = mount();
	fireEvent.click(await within(navbar()).findByRole('button', { name: /Действия/ }));
	await act(() => router.navigate('/chat/b'));
	expect(within(navbar()).getByRole('button', { name: 'Действия с чатом «Чат B»' })).toBeInTheDocument();
	expect(within(navbar()).queryByRole('group')).not.toBeInTheDocument();
	act(() => useConversationsStore.getState().touchConversation('b', 'Длинное название '.repeat(20)));
	expect(within(navbar()).getByRole('button', { name: /Длинное название/ })).toHaveTextContent('Длинное название');
});

it('offers the same existing actions for a project chat and none for a deleted chat', async () => {
	const { router } = mount('/chat/p');
	fireEvent.click(await within(navbar()).findByRole('button', { name: /Проектный чат/ }));
	expect(within(navbar()).getByRole('button', { name: 'Переименовать' })).toBeInTheDocument();
	expect(within(navbar()).getByRole('button', { name: 'В корзину' })).toBeInTheDocument();
	act(() => useConversationsStore.getState().upsertConversation({ ...project, deletedAt: '2026-01-01' }));
	expect(within(navbar()).queryByRole('group')).not.toBeInTheDocument();
	expect(within(navbar()).queryByRole('button', { name: /Действия/ })).not.toBeInTheDocument();
	await act(() => router.navigate('/knowledge'));
	expect(screen.queryByRole('navigation', { name: 'Навигация чата' })).not.toBeInTheDocument();
});
