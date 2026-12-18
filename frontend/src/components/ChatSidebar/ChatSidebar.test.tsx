import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ChatSidebar } from './ChatSidebar';

import { useConversationsStore } from '../../stores/conversationsStore';
import { useUiStore } from '../../stores/uiStore';
import { useSidebarStore } from '../../stores/sidebarStore';
import { useKnowledgeStore } from '../../stores/knowledgeStore';
import { useChatStore } from '../../stores/chatStore';

const api = vi.hoisted(() => ({
	emptyConversationTrash: vi.fn(),
	emptyKnowledgeTrash: vi.fn(),
	listDeletedConversations: vi.fn(),
	listDeletedKnowledgeItems: vi.fn(),
	listConversations: vi.fn(),
	permanentlyDeleteConversation: vi.fn(),
	permanentlyDeleteKnowledgeItem: vi.fn(),
	restoreConversation: vi.fn(),
	restoreKnowledgeItem: vi.fn(),
}));

vi.mock('../../api/chatApi', () => api);

const projectsApi = vi.hoisted(() => ({
	listProjects: vi.fn(), createProject: vi.fn(), renameProject: vi.fn(),
	archiveProject: vi.fn(), restoreProject: vi.fn(), deleteProject: vi.fn(),
}));
vi.mock('../../api/projectsApi', () => projectsApi);

const conversation = {
	id: 'chat-1',
	title: 'Короткий чат',
	createdAt: '',
	updatedAt: '',
};

function renderSidebar(isCollapsed = false, role: 'user' | 'admin' | 'owner' = 'user', withProjects = false) {
	const onSelect = vi.fn();
	const onRename = vi.fn();
	const onDelete = vi.fn();
	const onOpenProfile = vi.fn();
	const onOpenSettings = vi.fn();
	const onOpenAdmin = vi.fn();
	const onLogout = vi.fn();

	if (useUiStore.getState().isSidebarCollapsed !== isCollapsed) {
		useUiStore.getState().toggleSidebarCollapsed();
	}

	render(
		<ChatSidebar
			user={{ id: 'user', email: 'user@example.com', login: 'user', role }}
			activeConversationId="chat-1"
			onOpenProject={withProjects ? vi.fn() : undefined}
			onProjectDeleted={withProjects ? vi.fn() : undefined}
			onProjectChanged={withProjects ? vi.fn() : undefined}
			onSelect={onSelect}
			onNew={vi.fn()}
			onDelete={onDelete}
			onRename={onRename}
			onLogout={onLogout}
			onOpenKnowledge={vi.fn()}
			onOpenProfile={onOpenProfile}
			onOpenSettings={onOpenSettings}
			onOpenAdmin={onOpenAdmin}
		/>,
	);

	return { onSelect, onRename, onDelete, onOpenProfile, onOpenSettings, onOpenAdmin, onLogout };
}

describe('ChatSidebar menus', () => {
	beforeEach(() => {
		vi.clearAllMocks();

		api.listDeletedConversations.mockResolvedValue([]);
		api.listDeletedKnowledgeItems.mockResolvedValue([]);
		api.listConversations.mockResolvedValue([conversation]);
		projectsApi.listProjects.mockResolvedValue({ projects: [], page: 1, pageSize: 20, total: 0, totalPages: 0 });

		useConversationsStore.getState().setConversations([conversation]);
		useConversationsStore.getState().setDeletedConversations([]);
		useConversationsStore.getState().setSearch('');
		useUiStore.getState().setSidebarOpen(false);

		useKnowledgeStore.getState().setDeletedItems([]);
		useChatStore.getState().resetConversation();

		useSidebarStore.getState().setConversationMenuId(null);
		useSidebarStore.getState().setAccountOpen(false);
		useSidebarStore.getState().setDialog(null);
	});

	it('renames a chat through the custom dialog', () => {
		const { onRename } = renderSidebar();

		fireEvent.click(
			screen.getByRole('button', {
				name: /действия с чатом/i,
			}),
		);

		fireEvent.click(
			screen.getByRole('button', {
				name: 'Переименовать',
			}),
		);

		const input = screen.getByDisplayValue('Короткий чат');

		fireEvent.change(input, {
			target: { value: 'Новое название' },
		});

		fireEvent.click(
			screen.getByRole('button', {
				name: 'Сохранить',
			}),
		);

		expect(onRename).toHaveBeenCalledWith(conversation, 'Новое название');
	});

	it('keeps project conversations out of the ordinary chat history', () => {
		useConversationsStore.getState().setConversations([conversation, { ...conversation, id: 'project-chat', title: 'Диалог проекта', projectId: 'project-1' }]);
		renderSidebar();
		expect(screen.getByRole('button', { name: 'Короткий чат' })).toBeInTheDocument();
		expect(screen.queryByRole('button', { name: 'Диалог проекта' })).not.toBeInTheDocument();
	});

	it('keeps many projects and chats in one scrolling region below fixed controls', async () => {
		const projects = Array.from({ length: 20 }, (_, index) => ({
			id: `project-${index}`, name: `Проект ${index}`, archivedAt: null, createdAt: '', updatedAt: '',
		}));
		projectsApi.listProjects.mockResolvedValue({ projects, page: 1, pageSize: 20, total: 20, totalPages: 1 });
		useConversationsStore.getState().setConversations(Array.from({ length: 40 }, (_, index) => ({
			id: `chat-${index}`, title: `Чат ${index}`, createdAt: '', updatedAt: '', projectId: null,
		})));
		renderSidebar(false, 'user', true);
		const scrollRegion = screen.getByRole('navigation', { name: 'Проекты и диалоги' });
		await screen.findByRole('button', { name: 'Проект 19' });
		expect(scrollRegion.firstElementChild).toHaveClass('project-section');
		expect(scrollRegion).toContainElement(screen.getByRole('button', { name: 'Чат 39' }));
		expect(scrollRegion.querySelectorAll('.chat-sidebar__item')).toHaveLength(60);
		expect(scrollRegion.querySelector('.project-section__list--scroll')).toBeNull();
		expect(scrollRegion).not.toContainElement(screen.getByRole('button', { name: 'Поиск диалогов' }));
		expect(scrollRegion).not.toContainElement(screen.getByRole('button', { name: 'user' }));
		fireEvent.click(screen.getByRole('button', { name: 'Действия с проектом «Проект 19»' }));
		expect(screen.getByRole('button', { name: 'Переименовать' })).toBeInTheDocument();
	});

	it('opens profile and settings from the user account menu without admin access', () => {
		const { onOpenProfile, onOpenSettings, onLogout } = renderSidebar();

		fireEvent.click(
			screen.getByRole('button', {
				name: 'user',
			}),
		);

		expect(screen.getByText('Личная учётная запись')).toBeInTheDocument();
		expect(screen.getByRole('button', { name: 'Профиль' })).toBeInTheDocument();
		expect(screen.getByRole('button', { name: 'Настройки' })).toBeInTheDocument();

		expect(screen.getByRole('button', { name: 'Корзина' })).toBeInTheDocument();

		expect(screen.getByRole('button', { name: 'Выйти' })).toBeInTheDocument();
		expect(screen.queryByRole('button', { name: 'Администрирование' })).not.toBeInTheDocument();
		expect(screen.queryByText('Admin')).not.toBeInTheDocument();

		fireEvent.click(screen.getByRole('button', { name: 'Профиль' }));
		expect(onOpenProfile).toHaveBeenCalledOnce();

		fireEvent.click(screen.getByRole('button', { name: 'user' }));

		fireEvent.click(
			screen.getByRole('button', {
				name: 'Настройки',
			}),
		);

		expect(onOpenSettings).toHaveBeenCalledOnce();
		expect(screen.queryByRole('dialog', { name: 'Общие' })).not.toBeInTheDocument();

		fireEvent.click(screen.getByRole('button', { name: 'user' }));
		fireEvent.click(screen.getByRole('button', { name: 'Выйти' }));
		expect(onLogout).toHaveBeenCalledOnce();
	});

	it.each([
		['admin', 'Admin'],
		['owner', 'Owner'],
	] as const)('shows administrative navigation and the %s role badge', (role, badge) => {
		const { onOpenAdmin } = renderSidebar(false, role);

		fireEvent.click(screen.getByRole('button', { name: 'user' }));
		expect(screen.getByText(badge)).toBeInTheDocument();
		fireEvent.click(screen.getByRole('button', { name: 'Администрирование' }));

		expect(onOpenAdmin).toHaveBeenCalledOnce();
	});

	it('opens unified trash with chats and knowledge tabs', async () => {
		const deletedChat = {
			...conversation,
			id: 'deleted-chat',
			title: 'Удалённый чат',
			deletedAt: '2026-09-01T10:00:00Z',
		};

		const deletedKnowledge = {
			id: 'deleted-knowledge',
			sourceType: 'manual',
			title: 'Удалённая запись',
			content: 'Текст',
			mimeType: 'text/markdown',
			fileName: 'deleted.md',
			rating: 4,
			sourceMessageId: 'assistant-linked',
			approach: null,
			isActive: true,
			metadata: {},
			filters: {
				geo: null,
				celebrity: null,
				offer: null,
				news_source: null,
			},
			createdAt: '',
			updatedAt: '',
			deletedAt: '2026-09-02T10:00:00Z',
		};

		api.listDeletedConversations.mockResolvedValue([deletedChat]);
		api.listDeletedKnowledgeItems.mockResolvedValue([deletedKnowledge]);

		api.restoreKnowledgeItem.mockResolvedValue({
			...deletedKnowledge,
			deletedAt: null,
		});
		useChatStore.getState().setConversationMessages('conversation-1', [
			{
				id: 'assistant-linked',
				role: 'assistant',
				content: 'Ответ',
				status: 'done',
				knowledgeItem: { id: 'deleted-knowledge', deletedAt: deletedKnowledge.deletedAt },
				rating: {
					id: 'message-rating',
					score: 2,
					createdAt: '',
					updatedAt: '',
				},
			},
		]);

		renderSidebar();

		fireEvent.click(
			screen.getByRole('button', {
				name: 'user',
			}),
		);

		fireEvent.click(
			screen.getByRole('button', {
				name: 'Корзина',
			}),
		);

		expect(await screen.findByText('Удалённый чат')).toBeInTheDocument();

		expect(
			screen.getByRole('tab', {
				name: 'Чаты (1)',
			}),
		).toHaveAttribute('aria-selected', 'true');

		const knowledgeTab = screen.getByRole('tab', {
			name: 'База знаний (1)',
		});

		fireEvent.click(knowledgeTab);

		expect(knowledgeTab).toHaveAttribute('aria-selected', 'true');

		expect(screen.getByText('Удалённая запись')).toBeInTheDocument();

		fireEvent.click(
			screen.getByRole('button', {
				name: 'Восстановить',
			}),
		);

		await waitFor(() => {
			expect(api.restoreKnowledgeItem).toHaveBeenCalledWith('deleted-knowledge');
		});

		await waitFor(() => {
			expect(useKnowledgeStore.getState().deletedItems).toEqual([]);

			expect(useKnowledgeStore.getState().items.some((item) => item.id === 'deleted-knowledge')).toBe(true);
		});
		const restoredMessage = useChatStore.getState().messagesByConversation['conversation-1'][0];
		expect(restoredMessage.rating?.score).toBe(4);
		expect(restoredMessage.knowledgeItem).toEqual(expect.objectContaining({
			id: 'deleted-knowledge',
			deletedAt: null,
			rating: 4,
		}));
	});

	it('opens search from the header and restores focus after closing', async () => {
		renderSidebar();
		const trigger = screen.getByRole('button', { name: 'Поиск диалогов' });
		fireEvent.click(trigger);
		expect(await screen.findByRole('dialog', { name: 'Поиск диалогов' })).toBeInTheDocument();
		const input = screen.getByRole('combobox', { name: 'Поиск по диалогам' });
		expect(input).toHaveFocus();
		fireEvent.change(input, { target: { value: 'запрос' } });
		fireEvent.click(screen.getByRole('button', { name: 'Закрыть поиск (Esc)' }));
		expect(screen.queryByRole('dialog', { name: 'Поиск диалогов' })).not.toBeInTheDocument();
		await waitFor(() => expect(trigger).toHaveFocus());
		fireEvent.click(trigger);
		expect(screen.getByRole('combobox', { name: 'Поиск по диалогам' })).toHaveValue('');
		expect(api.listConversations).toHaveBeenCalledTimes(2);
	});

	it.each(['ctrlKey', 'metaKey'] as const)('opens search with %s while the sidebar remains collapsed', async (modifier) => {
		renderSidebar(true);
		expect(screen.queryByRole('button', { name: 'Поиск диалогов' })).not.toBeInTheDocument();
		fireEvent.keyDown(document, { key: 'k', [modifier]: true });
		expect(await screen.findByRole('dialog', { name: 'Поиск диалогов' })).toBeInTheDocument();
		expect(useUiStore.getState().isSidebarCollapsed).toBe(true);
	});

	it('keeps focus in search when reopened before the prior focus restoration frame', async () => {
		renderSidebar();
		const trigger = screen.getByRole('button', { name: 'Поиск диалогов' });
		fireEvent.click(trigger);
		fireEvent.click(screen.getByRole('button', { name: 'Закрыть поиск (Esc)' }));
		fireEvent.click(trigger);
		await waitFor(() => expect(screen.getByRole('combobox', { name: 'Поиск по диалогам' })).toHaveFocus());
	});

	it('does not steal Cmd+K from another open dialog', () => {
		renderSidebar();
		fireEvent.click(screen.getByRole('button', { name: /Действия с чатом/i }));
		fireEvent.click(screen.getByRole('button', { name: 'Переименовать' }));
		fireEvent.keyDown(document, { key: 'k', metaKey: true });
		expect(screen.queryByRole('dialog', { name: 'Поиск диалогов' })).not.toBeInTheDocument();
	});
});
