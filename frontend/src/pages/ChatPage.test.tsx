import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ChatPage } from './ChatPage';
import { ToastProvider } from '../components/Toast/ToastProvider';
import { ApiError } from '../api/httpClient';
import type { StreamEvent } from '../api/chatApi';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { useChatStore } from '../stores/chatStore';
import { usePromptStore } from '../stores/promptStore';
import { useFilesStore } from '../stores/filesStore';
import { useConversationsStore } from '../stores/conversationsStore';
import { useMessageUiStore } from '../stores/messageUiStore';
import { AppLayout } from '../components/AppLayout/AppLayout';
import type { KnowledgeCreateSource } from '../types/chat';
import { getProject, listProjects, archiveProject, restoreProject } from '../api/projectsApi';

const api = vi.hoisted(() => ({
	createConversation: vi.fn(),
	deleteConversation: vi.fn(),
	emptyConversationTrash: vi.fn(),
	emptyKnowledgeTrash: vi.fn(),
	listDeletedConversations: vi.fn(),
	listDeletedKnowledgeItems: vi.fn(),
	permanentlyDeleteConversation: vi.fn(),
	permanentlyDeleteKnowledgeItem: vi.fn(),
	restoreConversation: vi.fn(),
	restoreKnowledgeItem: vi.fn(),
	getConversation: vi.fn(),
	getConversationGeneration: vi.fn(),
	getGenerationRun: vi.fn(),
	getMessageKnowledgeLink: vi.fn(),
	listConversations: vi.fn(),
	loadAttachmentFile: vi.fn(),
	renameConversation: vi.fn(),
	streamChat: vi.fn(),
	resumeGeneration: vi.fn(),
	stopGeneration: vi.fn(),
	activateMessageBranch: vi.fn(),
	createMessageMarkdownFile: vi.fn(),
	removeMessageRating: vi.fn(),
	saveAttachmentToKnowledge: vi.fn(),
	saveMessageToKnowledge: vi.fn(),
	setMessageRating: vi.fn(),
}));

vi.mock('../api/chatApi', () => api);
vi.mock('../api/projectsApi', () => ({
	listProjects: vi.fn().mockResolvedValue({ projects: [], page: 1, pageSize: 20, total: 0, totalPages: 1 }),
	getProject: vi.fn(),
	archiveProject: vi.fn(),
	restoreProject: vi.fn(),
}));

const conversation = {
	id: 'conversation-1',
	title: 'Диалог с ошибкой',
	createdAt: '2026-08-21T00:00:00Z',
	updatedAt: '2026-08-21T00:00:00Z',
};

function KnowledgeSourceProbe() {
	const location = useLocation();
	const source = (location.state as { knowledgeSource?: KnowledgeCreateSource } | null)?.knowledgeSource;
	return <pre data-testid="knowledge-source">{JSON.stringify(source)}</pre>;
}

function renderChatPage(initialEntry = `/chat/${conversation.id}`) {
	return render(
		<MemoryRouter initialEntries={[initialEntry]}>
			<ToastProvider>
				<Routes>
					<Route element={<AppLayout user={{ id: 'user', email: 'user@example.com', login: 'user', role: 'user' }} onLogout={vi.fn()} />}>
						<Route path="/chat/:chatId" element={<ChatPage />} />
						<Route path="/knowledge/new" element={<KnowledgeSourceProbe />} />
					</Route>
				</Routes>
			</ToastProvider>
		</MemoryRouter>,
	);
}

beforeEach(() => {
	vi.mocked(getProject).mockReset();
	vi.mocked(listProjects).mockResolvedValue({ projects: [], page: 1, pageSize: 20, total: 0, totalPages: 1 });
	useChatStore.getState().resetConversation();
	usePromptStore.getState().reset();
	useFilesStore.getState().reset();
	useConversationsStore.getState().reset();
	useMessageUiStore.getState().reset();
	api.getConversationGeneration.mockResolvedValue(null);
	api.resumeGeneration.mockResolvedValue(undefined);
	api.stopGeneration.mockResolvedValue('stopped');
});

it('archives and restores an open project chat without reloading messages or losing its draft', async () => {
	vi.clearAllMocks();
	let project = { id: 'one', name: 'Проект один', archivedAt: null as string | null, createdAt: '2026-01-01', updatedAt: '2026-01-01' };
	vi.mocked(listProjects).mockImplementation(async (options) => ({ projects: Boolean(project.archivedAt) === Boolean(options?.archived) ? [project] : [], page: 1, pageSize: 20, total: 1, totalPages: 1 }));
	vi.mocked(getProject).mockResolvedValue(project);
	vi.mocked(archiveProject).mockImplementation(async () => { project = { ...project, archivedAt: '2026-01-02', updatedAt: '2026-01-02' }; return project; });
	vi.mocked(restoreProject).mockImplementation(async () => { project = { ...project, archivedAt: null, updatedAt: '2026-01-03' }; return project; });
	api.listConversations.mockResolvedValue([]);
	api.getConversation.mockResolvedValue({ ...conversation, projectId: 'one', messages: [
		{ id: 'user-archive', role: 'user', content: 'Сохранённый запрос', status: 'done', attachments: [] },
		{ id: 'answer-archive', role: 'assistant', content: 'Сохранённый ответ', status: 'done', replyToId: 'user-archive', attachments: [] },
	] });
	renderChatPage();
	await screen.findByText('Сохранённый ответ');
	const input = screen.getByRole('textbox', { name: 'Введите запрос' });
	fireEvent.change(input, { target: { value: 'Сохранённый черновик' } });
	const file = new File(['draft'], 'draft.txt', { type: 'text/plain' });
	act(() => useFilesStore.getState().addFiles([file]));
	expect(screen.getByRole('button', { name: 'Редактировать сообщение' })).toBeInTheDocument();
	fireEvent.click(screen.getByRole('button', { name: 'Действия с проектом «Проект один»' }));
	fireEvent.click(screen.getByRole('button', { name: /^Архивировать$/ }));
	fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: /^Архивировать$/ }));
	await waitFor(() => expect(input).toBeDisabled());
	expect(screen.getByRole('button', { name: 'Отправить сообщение' })).toBeDisabled();
	expect(screen.queryByRole('button', { name: 'Редактировать сообщение' })).not.toBeInTheDocument();
	expect(screen.queryByRole('button', { name: 'Повторить' })).not.toBeInTheDocument();
	fireEvent.click(screen.getByRole('button', { name: /^Архив проектов$/ }));
	fireEvent.click(await screen.findByRole('button', { name: 'Действия с проектом «Проект один»' }));
	fireEvent.click(screen.getByRole('button', { name: /^Восстановить$/ }));
	fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: /^Восстановить$/ }));
	await waitFor(() => expect(input).toBeEnabled());
	expect(input).toHaveValue('Сохранённый черновик');
	expect(useFilesStore.getState().files).toEqual([file]);
	expect(screen.getByText('Сохранённый ответ')).toBeInTheDocument();
	expect(api.getConversation).toHaveBeenCalledTimes(1);
	expect(getProject).toHaveBeenCalledTimes(1);
	expect(screen.getByRole('button', { name: 'Редактировать сообщение' })).toBeInTheDocument();
});

it('resolves a direct project chat from the server and links back to its project', async () => {
	api.listConversations.mockResolvedValue([]);
	api.getConversation.mockResolvedValue({ ...conversation, projectId: 'one', messages: [] });
	vi.mocked(getProject).mockResolvedValue({ id: 'one', name: 'Проект один', archivedAt: null, createdAt: '', updatedAt: '' });
	renderChatPage();
	await waitFor(() => expect(document.querySelector('.chat-page__project-link')).toHaveTextContent('Проект один'));
	expect(getProject).toHaveBeenCalledWith('one');
});

it('disables generation in a direct chat whose project is archived', async () => {
	api.listConversations.mockResolvedValue([]);
	api.getConversation.mockResolvedValue({ ...conversation, projectId: 'one', messages: [] });
	vi.mocked(getProject).mockResolvedValue({ id: 'one', name: 'Архив', archivedAt: '2026-01-03', createdAt: '', updatedAt: '' });
	renderChatPage();
	expect(await screen.findByText('Проект в архиве. Новые сообщения недоступны.')).toBeInTheDocument();
	expect(screen.getByRole('textbox', { name: 'Введите запрос' })).toBeDisabled();
});

describe('ChatPage retry', () => {
	beforeEach(() => {
		vi.clearAllMocks();
		api.listConversations.mockResolvedValue([conversation]);
		api.getConversation.mockResolvedValue({
			...conversation,
			messages: [
				{ id: 'user-1', role: 'user', content: 'Повтори меня', status: 'done', attachments: [] },
				{ id: 'error-1', role: 'assistant', content: 'Ошибка AI', status: 'error', attachments: [] },
			],
		});
		api.streamChat.mockImplementation(() => new Promise<void>(() => undefined));
	});

	it('adds an optimistic copy of the user message when retry starts', async () => {
		renderChatPage();

		fireEvent.click(await screen.findByRole('button', { name: 'Повторить' }));

		const messageList = document.querySelector('.message-list');
		expect(messageList).not.toBeNull();
		await waitFor(() => expect(within(messageList as HTMLElement).getAllByText('Повтори меня')).toHaveLength(2));
		expect(api.streamChat).toHaveBeenCalledWith(expect.objectContaining({ retryMessageId: 'user-1' }));
	});

	it('maps an HTTP failure before stream metadata from pending to the dedicated error UI', async () => {
		api.streamChat.mockRejectedValueOnce(new ApiError('AI_SERVICE_ERROR', 502, 'request-502'));
		const { container } = renderChatPage();

		const prompt = await screen.findByRole('textbox', { name: /введите запрос/i });
		fireEvent.change(prompt, { target: { value: 'Запрос с ошибкой' } });
		fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));

		const safeText = await screen.findByText(/AI-сервис временно недоступен/i);
		const alert = safeText.closest('[role="alert"]');
		expect(alert).not.toBeNull();
		if (!alert) throw new Error('Error UI is missing');
		expect(alert).toHaveTextContent('request-502');
		expect(alert.closest('.message')).toHaveClass('message--error');
		expect(alert.closest('.message')?.querySelector('.message__content')).toBeNull();
		expect(container.querySelector('.message__content--pending')).not.toBeInTheDocument();
	});

	it('keeps a pre-metadata HTTP error when the initial history request resolves later', async () => {
		let resolveConversation!: (value: typeof conversation & { messages: [] }) => void;
		api.getConversation.mockReturnValueOnce(new Promise((resolve) => { resolveConversation = resolve; }));
		api.streamChat.mockRejectedValueOnce(new ApiError('AI_SERVICE_ERROR', 502, 'request-502'));
		const { container } = renderChatPage();

		await waitFor(() => expect(useChatStore.getState().isLoadingConversation).toBe(true));
		fireEvent.change(await screen.findByRole('textbox', { name: /введите запрос/i }), {
			target: { value: 'Запрос с ошибкой' },
		});
		fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
		await waitFor(() => expect(useChatStore.getState().messagesByConversation[conversation.id]?.at(-1)?.status).toBe('error'));

		resolveConversation({ ...conversation, messages: [] });

		await waitFor(() => expect(useChatStore.getState().isLoadingConversation).toBe(false));
		const errorText = await screen.findByText(/AI-сервис временно недоступен/i);
		const alert = errorText.closest('[role="alert"]');
		expect(alert).not.toBeNull();
		if (!alert) throw new Error('Error UI is missing');
		expect(alert).toHaveTextContent('request-502');
		expect(alert.closest('.message')).toHaveClass('message--error');
		expect(container.querySelector('.message__content--pending')).not.toBeInTheDocument();
	});

	it('reconciles persisted messages after a Summary 503 and displays the successful retry', async () => {
		const initialMessages = [
			{
				id: 'user-before-summary-error', role: 'user' as const, content: 'Предыдущий запрос', status: 'done' as const,
				attachments: [], branchGroupId: 'user-before-summary-error', replyToId: null, isActive: true,
			},
			{
				id: 'assistant-before-summary-error', role: 'assistant' as const, content: 'Предыдущий ответ', status: 'done' as const,
				attachments: [], replyToId: 'user-before-summary-error',
			},
		];
		const persistedFailedMessages = [
			...initialMessages,
			{
				id: 'persisted-failed-user', role: 'user' as const, content: 'Вопрос после 503', status: 'done' as const,
				attachments: [], branchGroupId: 'persisted-failed-user', replyToId: 'assistant-before-summary-error', isActive: true,
			},
			{
				id: 'persisted-failed-assistant', role: 'assistant' as const,
				content: 'Не удалось безопасно восстановить контекст диалога', status: 'error' as const,
				attachments: [], replyToId: 'persisted-failed-user', errorCode: 'BRANCH_SUMMARY_UNAVAILABLE',
			},
		];
		api.getConversation
			.mockResolvedValueOnce({ ...conversation, messages: initialMessages })
			.mockResolvedValueOnce({ ...conversation, messages: persistedFailedMessages });
		api.streamChat
			.mockRejectedValueOnce(new ApiError('BRANCH_SUMMARY_UNAVAILABLE', 503, 'summary-503'))
			.mockImplementationOnce(async ({ onEvent }: { onEvent: (event: StreamEvent) => void }) => {
				onEvent({
					type: 'meta',
					conversationId: conversation.id,
					conversationTitle: conversation.title,
					userMessage: {
						id: 'retry-user', role: 'user', content: 'Вопрос после 503', status: 'done', attachments: [],
						branchGroupId: 'retry-user', replyToId: 'persisted-failed-assistant', isActive: true,
					},
					assistantMessageId: 'retry-assistant',
					requestId: 'retry-success',
				});
				onEvent({ type: 'delta', content: 'Новый ответ виден без перезагрузки' });
				onEvent({
					type: 'done',
					messageId: 'retry-assistant',
					message: {
						id: 'retry-assistant', role: 'assistant', content: 'Новый ответ виден без перезагрузки',
						status: 'done', attachments: [], replyToId: 'retry-user',
					},
				});
			});
		renderChatPage();

		fireEvent.change(await screen.findByRole('textbox', { name: /введите запрос/i }), {
			target: { value: 'Вопрос после 503' },
		});
		fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));

		await waitFor(() => expect(api.getConversation).toHaveBeenCalledTimes(2));
		await waitFor(() => expect(useChatStore.getState().messagesByConversation[conversation.id])
			.toEqual(expect.arrayContaining([expect.objectContaining({ id: 'persisted-failed-user' })])));
		fireEvent.click(await screen.findByRole('button', { name: 'Повторить' }));

		expect(await screen.findByText('Новый ответ виден без перезагрузки')).toBeVisible();
		expect(api.streamChat).toHaveBeenLastCalledWith(expect.objectContaining({ retryMessageId: 'persisted-failed-user' }));
		expect(useChatStore.getState().messagesByConversation[conversation.id]).toEqual(
			expect.arrayContaining([
				expect.objectContaining({ id: 'retry-assistant', status: 'done', content: 'Новый ответ виден без перезагрузки' }),
			]),
		);
		expect(screen.getByRole('complementary', { name: 'Карта запросов' })).toHaveTextContent('Вопрос после 503');
	});

	it('maps an error event after stream metadata from streaming to the dedicated error UI', async () => {
		api.getConversation.mockResolvedValueOnce({ ...conversation, messages: [] });
		api.streamChat.mockImplementationOnce(async ({ onEvent }: { onEvent: (event: StreamEvent) => void }) => {
			onEvent({
				type: 'meta',
				conversationId: conversation.id,
				conversationTitle: conversation.title,
				userMessage: { id: 'user-stream', role: 'user', content: 'Потоковая ошибка', status: 'done', attachments: [] },
				assistantMessageId: 'assistant-stream',
				requestId: 'stream-request',
			});
			onEvent({ type: 'delta', content: 'Начало ответа' });
			onEvent({ type: 'error', code: 'AI_GENERATION_TIMEOUT', message: 'internal', requestId: 'timeout-request' });
			throw new ApiError('AI_GENERATION_TIMEOUT', 200, 'timeout-request');
		});
		const { container } = renderChatPage();
		fireEvent.change(await screen.findByRole('textbox', { name: /введите запрос/i }), {
			target: { value: 'Потоковая ошибка' },
		});
		fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
		const errorText = await screen.findByText('Превышено время ожидания ответа');
		const alert = errorText.closest('[role="alert"]');
		expect(alert).not.toBeNull();
		expect(alert?.closest('.message')).toHaveClass('message--error');
		expect(container.querySelector('.message__content--pending')).not.toBeInTheDocument();
		expect(screen.getByRole('button', { name: 'Повторить' })).toBeVisible();
	});
});

describe('ChatPage assistant title extraction', () => {
	const content = '1. **Ласковый след**\n\nТихий шёпот утра,\nИ хвост, как клятва, виляя,';

	beforeEach(() => {
		vi.clearAllMocks();
		api.listConversations.mockResolvedValue([conversation]);
		api.getMessageKnowledgeLink.mockResolvedValue(null);
	});

	it('uses the semantic response title when creating a Markdown file', async () => {
		api.getConversation.mockResolvedValue({
			...conversation,
			messages: [{ id: 'assistant-title', role: 'assistant', content, status: 'done', attachments: [] }],
		});
		api.createMessageMarkdownFile.mockResolvedValue({
			created: true,
			attachment: {
				id: 'generated-file', name: 'Ласковый след.md', size: 42, type: 'text/markdown',
				url: '/file', isImage: false, generated: true,
			},
		});
		renderChatPage();

		fireEvent.click(await screen.findByRole('button', { name: 'Создать файл' }));
		await waitFor(() => expect(api.createMessageMarkdownFile).toHaveBeenCalledWith('assistant-title', 'Ласковый след'));
	});

	it('uses the selected generated file name and content instead of the response text', async () => {
		const fileContent = 'Тихий шёпот осени\nЛистья кружат над землёй.';
		api.getConversation.mockResolvedValue({
			...conversation,
			messages: [{
				id: 'assistant-title', role: 'assistant', content: 'Файл подготовлен. Его можно скачать ниже.', status: 'done',
				attachments: [{
					id: 'generated-file', name: 'poem.txt', size: 42, type: 'text/plain',
					url: '/file', isImage: false, generated: true,
				}],
			}],
		});
		api.loadAttachmentFile.mockResolvedValue(new File([fileContent], 'poem.txt', { type: 'text/plain' }));
		renderChatPage();

		fireEvent.click(await screen.findByRole('button', { name: 'Добавить в базу' }));
		fireEvent.click(screen.getByRole('option', { name: /Файл «poem.txt»/ }));
		const source = JSON.parse((await screen.findByTestId('knowledge-source')).textContent ?? '{}') as KnowledgeCreateSource;
		expect(api.loadAttachmentFile).toHaveBeenCalledWith(expect.objectContaining({ id: 'generated-file', name: 'poem.txt' }));
		expect(source.title).toBe('poem.txt');
		expect(source.content).toBe(fileContent);
		expect(source.fileName).toBe('poem.txt');
	});
});

describe('ChatPage lazy conversation creation', () => {
	beforeEach(() => {
		vi.clearAllMocks();
		api.listConversations.mockResolvedValue([conversation]);
		api.streamChat.mockResolvedValue(undefined);
		api.createConversation.mockResolvedValue({ ...conversation, id: 'created-on-send', title: 'Новый чат' });
	});

	it('keeps /chat/new virtual and creates exactly one conversation on the first submit', async () => {
		renderChatPage('/chat/new');
		const prompt = await screen.findByRole('textbox', { name: /введите запрос/i });
		await waitFor(() => expect(prompt).toHaveFocus());
		expect(api.createConversation).not.toHaveBeenCalled();
		expect(api.getConversation).not.toHaveBeenCalled();
		fireEvent.change(prompt, { target: { value: 'Первый запрос' } });
		const form = prompt.closest('form');
		if (!form) throw new Error('Prompt form is missing');
		fireEvent.submit(form);
		fireEvent.submit(form);
		await waitFor(() => expect(api.streamChat).toHaveBeenCalledTimes(1));
		expect(api.createConversation).toHaveBeenCalledTimes(1);
		expect(api.streamChat).toHaveBeenCalledWith(
			expect.objectContaining({ conversationId: 'created-on-send', prompt: 'Первый запрос' }),
		);
	});

	it('restores prompt focus across chat routes and repeated new-chat actions', async () => {
		const secondConversation = { ...conversation, id: 'conversation-2', title: 'Второй чат' };
		api.listConversations.mockResolvedValue([conversation, secondConversation]);
		api.getConversation.mockImplementation(async (id: string) => ({
			...(id === conversation.id ? conversation : secondConversation),
			messages: [],
		}));
		renderChatPage();
		const prompt = await screen.findByRole('textbox', { name: /введите запрос/i });
		await waitFor(() => expect(prompt).toHaveFocus());

		const newChatButton = within(document.querySelector('.chat-sidebar') as HTMLElement).getByRole('button', { name: 'Новый чат' });
		newChatButton.focus();
		fireEvent.click(newChatButton);
		await waitFor(() => expect(prompt).toHaveFocus());

		newChatButton.focus();
		fireEvent.click(newChatButton);
		await waitFor(() => expect(prompt).toHaveFocus());

		const secondChatButton = await screen.findByRole('button', { name: secondConversation.title });
		secondChatButton.focus();
		fireEvent.click(secondChatButton);
		await waitFor(() => expect(prompt).toHaveFocus());

		const firstChatButton = screen.getByRole('button', { name: conversation.title });
		firstChatButton.focus();
		fireEvent.click(firstChatButton);
		await waitFor(() => expect(prompt).toHaveFocus());
	});

	it('restores the prompt when creating the first conversation fails', async () => {
		api.createConversation.mockRejectedValueOnce(new ApiError('NETWORK_ERROR', 503, 'create-failed'));
		renderChatPage('/chat/new');
		const prompt = await screen.findByRole('textbox', { name: /введите запрос/i });
		fireEvent.change(prompt, { target: { value: 'Не теряй этот текст' } });
		fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
		await waitFor(() => expect(prompt).toHaveValue('Не теряй этот текст'));
		expect(api.streamChat).not.toHaveBeenCalled();
		expect(api.createConversation).toHaveBeenCalledTimes(1);
	});

	it('does not replace a new conversation error with an initial history load', async () => {
		api.streamChat.mockRejectedValueOnce(new ApiError('AI_SERVICE_ERROR', 502, 'request-502'));
		renderChatPage('/chat/new');

		const prompt = await screen.findByRole('textbox', { name: /введите запрос/i });
		fireEvent.change(prompt, { target: { value: 'Запрос с ошибкой' } });
		fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));

		const errorText = await screen.findByText(/AI-сервис временно недоступен/i);
		const alert = errorText.closest('[role="alert"]');
		expect(alert).not.toBeNull();
		if (!alert) throw new Error('Error UI is missing');
		expect(alert).toHaveTextContent('request-502');
		expect(alert.closest('.message')).toHaveClass('message--error');
		expect(api.getConversation).not.toHaveBeenCalled();
	});
});

describe('ChatPage conversation deletion', () => {
	it('aborts only the stream owned by the deleted conversation', async () => {
		vi.clearAllMocks();
		const secondConversation = { ...conversation, id: 'conversation-2', title: 'Второй чат' };
		api.listConversations.mockResolvedValue([conversation, secondConversation]);
		api.getConversation.mockImplementation(async (id: string) => ({
			...(id === conversation.id ? conversation : secondConversation),
			messages: [],
		}));
		const signals = new Map<string, AbortSignal>();
		api.streamChat.mockImplementation(({ conversationId, signal }: { conversationId: string; signal: AbortSignal }) => {
			signals.set(conversationId, signal);
			return new Promise<void>(() => undefined);
		});
		api.deleteConversation.mockResolvedValue(undefined);
		renderChatPage();

		const firstPrompt = await screen.findByRole('textbox', { name: /введите запрос/i });
		fireEvent.change(firstPrompt, { target: { value: 'Запрос в первый чат' } });
		fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
		await waitFor(() => expect(signals.has(conversation.id)).toBe(true));

		fireEvent.click(screen.getByRole('button', { name: 'Второй чат' }));
		const secondPrompt = await screen.findByRole('textbox', { name: /введите запрос/i });
		fireEvent.change(secondPrompt, { target: { value: 'Запрос во второй чат' } });
		fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
		await waitFor(() => expect(signals.has(secondConversation.id)).toBe(true));

		fireEvent.click(screen.getByRole('button', { name: `Действия с чатом «${conversation.title}»` }));
		fireEvent.click(screen.getByRole('button', { name: 'В корзину' }));
		fireEvent.click(
			screen.getByRole('button', {
				name: 'Переместить в корзину',
			}),
		);

		await waitFor(() => expect(api.deleteConversation).toHaveBeenCalledWith(conversation.id));
		expect(signals.get(conversation.id)?.aborted).toBe(true);
		expect(signals.get(secondConversation.id)?.aborted).toBe(false);
	});
});

describe('ChatPage linked knowledge restore', () => {
	it('uses the restored knowledge rating and locks it again', async () => {
		vi.clearAllMocks();
		api.listConversations.mockResolvedValue([conversation]);
		api.getConversation.mockResolvedValue({
			...conversation,
			messages: [
				{
					id: 'assistant-linked',
					role: 'assistant',
					content: 'Ответ',
					status: 'done',
					attachments: [],
					knowledgeItem: { id: 'knowledge-1', deletedAt: '2026-09-23T00:00:00Z' },
					rating: {
						id: 'message-rating',
						score: 2,
						createdAt: '2026-09-22T00:00:00Z',
						updatedAt: '2026-09-22T00:00:00Z',
					},
				},
			],
		});
		api.getMessageKnowledgeLink.mockResolvedValue({
			id: 'knowledge-1',
			deletedAt: '2026-09-23T00:00:00Z',
		});
		api.restoreKnowledgeItem.mockResolvedValue({
			id: 'knowledge-1',
			sourceType: 'assistant_message',
			sourceMessageId: 'assistant-linked',
			title: 'Ответ',
			content: 'Ответ',
			mimeType: 'text/markdown',
			fileName: 'answer.md',
			rating: 4,
			approach: null,
			isActive: true,
			metadata: {},
			filters: { geo: null, celebrity: null, offer: null, news_source: null },
			createdAt: '2026-09-22T00:00:00Z',
			updatedAt: '2026-09-24T00:00:00Z',
			deletedAt: null,
		});

		renderChatPage();
		fireEvent.click(await screen.findByRole('button', { name: 'В корзине' }));
		fireEvent.click(await screen.findByRole('button', { name: 'Восстановить' }));

		expect(await screen.findByRole('button', { name: 'В базе знаний' })).toBeVisible();
		expect(screen.getByRole('img', { name: 'Оценка ответа: 4 из 5' })).toBeVisible();
		expect(screen.queryByRole('button', { name: 'Поставить рейтинг 4 из 5' })).not.toBeInTheDocument();
		expect(useChatStore.getState().messagesByConversation[conversation.id][0].rating?.score).toBe(4);
	});
});

describe('ChatPage resumable generations', () => {
	const userMessage = {
		id: 'resume-user', role: 'user' as const, content: 'Продолжи', status: 'done' as const,
		attachments: [], branchGroupId: 'resume-user', replyToId: null, isActive: true,
	};
	const assistantMessage = {
		id: 'resume-assistant', role: 'assistant' as const, content: 'Частичный', status: 'streaming' as const,
		attachments: [], replyToId: 'resume-user',
	};
	const snapshot = {
		runId: 'resume-run',
		conversationId: conversation.id,
		branchAnchorMessageId: userMessage.id,
		assistantMessageId: assistantMessage.id,
		status: 'running' as const,
		content: 'Частичный',
		sequence: 1,
		errorCode: null,
		requestId: 'resume-request',
		message: assistantMessage,
	};

	beforeEach(() => {
		vi.clearAllMocks();
		api.listConversations.mockResolvedValue([conversation]);
		api.getConversation.mockResolvedValue({ ...conversation, messages: [userMessage, assistantMessage] });
		api.getConversationGeneration.mockResolvedValue(snapshot);
	});

	it('restores a running answer after page load without starting another AI request', async () => {
		api.resumeGeneration.mockImplementation(async ({ onEvent }: { onEvent: (event: StreamEvent) => void }) => {
			onEvent({
				type: 'snapshot', generationRunId: snapshot.runId, assistantMessageId: snapshot.assistantMessageId,
				sequence: 1, status: 'running', content: 'Частичный', message: assistantMessage,
			});
			onEvent({ type: 'delta', generationRunId: snapshot.runId, sequence: 2, content: ' ответ' });
			onEvent({
				type: 'done', generationRunId: snapshot.runId, sequence: 2, messageId: snapshot.assistantMessageId,
				message: { ...assistantMessage, content: 'Частичный ответ', status: 'done' },
			});
		});

		renderChatPage();

		expect(await screen.findByText('Частичный ответ')).toBeVisible();
		expect(api.resumeGeneration).toHaveBeenCalledWith(expect.objectContaining({
			runId: snapshot.runId,
			conversationId: conversation.id,
			assistantMessageId: snapshot.assistantMessageId,
		}));
		expect(api.streamChat).not.toHaveBeenCalled();
		expect(useChatStore.getState().messagesByConversation[conversation.id]).toHaveLength(2);
	});

	it('recovers after a temporary stream failure and ignores a duplicate sequence', async () => {
		api.resumeGeneration
			.mockRejectedValueOnce(new ApiError('NETWORK_ERROR', 0, 'lost-connection'))
			.mockImplementationOnce(async ({ onEvent }: { onEvent: (event: StreamEvent) => void }) => {
				onEvent({
					type: 'snapshot', generationRunId: snapshot.runId, assistantMessageId: snapshot.assistantMessageId,
					sequence: 1, status: 'running', content: 'Частичный', message: assistantMessage,
				});
				onEvent({ type: 'delta', generationRunId: snapshot.runId, sequence: 1, content: ' ДУБЛЬ' });
				onEvent({ type: 'delta', generationRunId: snapshot.runId, sequence: 2, content: ' ответ' });
				onEvent({ type: 'done', generationRunId: snapshot.runId, sequence: 2, messageId: snapshot.assistantMessageId });
			});

		renderChatPage();

		expect(await screen.findByText('Восстанавливаем подключение…')).toBeVisible();
		expect(await screen.findByText('Частичный ответ')).toBeVisible();
		expect(screen.queryByText(/ДУБЛЬ/)).not.toBeInTheDocument();
		expect(api.resumeGeneration).toHaveBeenCalledTimes(2);
		expect(useChatStore.getState().messagesByConversation[conversation.id]).toHaveLength(2);
	});

	it('calls the backend Stop endpoint and shows the stopped state', async () => {
		api.resumeGeneration.mockImplementation(({ signal }: { signal: AbortSignal }) => new Promise<void>((_resolve, reject) => {
			signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
		}));
		api.stopGeneration.mockResolvedValue('stopped');
		renderChatPage();

		await waitFor(() => expect(api.resumeGeneration).toHaveBeenCalled());
		fireEvent.click(screen.getByRole('button', { name: 'Остановить генерацию' }));

		await waitFor(() => expect(api.stopGeneration).toHaveBeenCalledWith(snapshot.assistantMessageId));
		expect(await screen.findByText('Генерация остановлена')).toBeVisible();
		expect(screen.getByRole('button', { name: 'Повторить' })).toBeVisible();
	});

	it('ends identical reconnect snapshots after four attempts without losing partial text', async () => {
		vi.useFakeTimers();
		try {
			api.resumeGeneration.mockImplementation(async ({ onEvent }: { onEvent: (event: StreamEvent) => void }) => {
				onEvent({ type: 'snapshot', generationRunId: snapshot.runId, assistantMessageId: snapshot.assistantMessageId,
					sequence: 1, status: 'running', content: 'Частичный', message: assistantMessage });
			});
			renderChatPage();
			await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
			expect(api.resumeGeneration).toHaveBeenCalledTimes(4);
			expect(useChatStore.getState().generationByConversation[conversation.id]).toBeUndefined();
			const message = useChatStore.getState().messagesByConversation[conversation.id].find((item) => item.id === assistantMessage.id);
			expect(message?.content).toBe('Частичный');
			expect(message?.status).toBe('error');
			expect(api.streamChat).not.toHaveBeenCalled();
		} finally { vi.useRealTimers(); }
	});

	it('resets reconnect budget only for progress and accepts terminal snapshot at unchanged sequence', async () => {
		vi.useFakeTimers();
		try {
			let count = 0;
			api.resumeGeneration.mockImplementation(async ({ onEvent }: { onEvent: (event: StreamEvent) => void }) => {
				count += 1;
				if (count === 3) onEvent({ type: 'delta', generationRunId: snapshot.runId, sequence: 2, content: ' ответ' });
				if (count === 5) onEvent({ type: 'snapshot', generationRunId: snapshot.runId,
					assistantMessageId: snapshot.assistantMessageId, sequence: 2, status: 'completed', content: 'Частичный ответ' });
			});
			renderChatPage();
			await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
			expect(api.resumeGeneration).toHaveBeenCalledTimes(5);
			expect(useChatStore.getState().generationByConversation[conversation.id]).toBeUndefined();
			const message = useChatStore.getState().messagesByConversation[conversation.id].find((item) => item.id === assistantMessage.id);
			expect(message?.content).toBe('Частичный ответ');
			expect(message?.status).toBe('done');
		} finally { vi.useRealTimers(); }
	});

	it('does not retry a forbidden subscription and preserves the partial answer', async () => {
		api.resumeGeneration.mockRejectedValue(new ApiError('INSUFFICIENT_ROLE',403));
		renderChatPage();
		await waitFor(() => expect(useChatStore.getState().generationByConversation[conversation.id]).toBeUndefined());
		expect(api.resumeGeneration).toHaveBeenCalledTimes(1);
		expect(useChatStore.getState().messagesByConversation[conversation.id].find((item) => item.id === assistantMessage.id)?.content).toBe('Частичный');
	});

	it('cancels reconnect backoff on unmount without another subscription', async () => {
		vi.useFakeTimers();
		try {
			api.resumeGeneration.mockResolvedValue(undefined);
			const view = renderChatPage();
			await act(async () => { await vi.advanceTimersByTimeAsync(1); });
			expect(api.resumeGeneration).toHaveBeenCalledTimes(1);
			view.unmount();
			await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
			expect(api.resumeGeneration).toHaveBeenCalledTimes(1);
		} finally { vi.useRealTimers(); }
	});

	it('repairs a sequence gap from a full snapshot without appending missing deltas twice', async () => {
		vi.useFakeTimers();
		try {
			api.resumeGeneration.mockImplementationOnce(async ({ onEvent }: { onEvent: (event: StreamEvent) => void }) => {
				onEvent({ type: 'delta', generationRunId: snapshot.runId, sequence: 3, content: ' конец' });
			}).mockImplementationOnce(async ({ onEvent }: { onEvent: (event: StreamEvent) => void }) => {
				onEvent({ type: 'snapshot', generationRunId: snapshot.runId, assistantMessageId: snapshot.assistantMessageId,
					sequence: 3, status: 'running', content: 'Частичный ответ конец' });
				onEvent({ type: 'delta', generationRunId: snapshot.runId, sequence: 3, content: ' ДУБЛЬ' });
				onEvent({ type: 'done', generationRunId: snapshot.runId, sequence: 3, messageId: snapshot.assistantMessageId });
			});
			renderChatPage();
			await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
			const message = useChatStore.getState().messagesByConversation[conversation.id].find((item) => item.id === assistantMessage.id);
			expect(message?.content).toBe('Частичный ответ конец');
			expect(message?.status).toBe('done');
			expect(api.resumeGeneration).toHaveBeenCalledTimes(2);
		} finally { vi.useRealTimers(); }
	});

	it('keeps a live quiet subscription open without a client idle timeout', async () => {
		vi.useFakeTimers();
		try {
			let signal!: AbortSignal;
			api.resumeGeneration.mockImplementation((options: { signal: AbortSignal }) => {
				signal = options.signal;
				return new Promise<void>((resolve) => options.signal.addEventListener('abort', () => resolve(), { once: true }));
			});
			const view = renderChatPage();
			await act(async () => { await vi.advanceTimersByTimeAsync(600_000); });
			expect(api.resumeGeneration).toHaveBeenCalledTimes(1);
			expect(signal.aborted).toBe(false);
			view.unmount();
			expect(signal.aborted).toBe(true);
		} finally { vi.useRealTimers(); }
	});

	it('shows an interrupted run after server restart without waiting forever', async () => {
		api.getConversationGeneration.mockResolvedValue({
			...snapshot,
			status: 'interrupted',
			content: 'Сохранённая часть',
			message: { ...assistantMessage, content: 'Сохранённая часть', status: 'cancelled' },
		});

		renderChatPage();

		expect(await screen.findByText('Генерация прервана')).toBeVisible();
		expect(screen.getByRole('button', { name: 'Повторить' })).toBeVisible();
		expect(api.resumeGeneration).not.toHaveBeenCalled();
	});

	it('aborts only the subscription when switching chats and does not send Stop', async () => {
		const secondConversation = { ...conversation, id: 'conversation-2', title: 'Второй чат' };
		api.listConversations.mockResolvedValue([conversation, secondConversation]);
		api.getConversation.mockImplementation(async (id: string) => ({
			...(id === conversation.id ? conversation : secondConversation),
			messages: id === conversation.id ? [userMessage, assistantMessage] : [],
		}));
		api.getConversationGeneration.mockImplementation(async (id: string) => id === conversation.id ? snapshot : null);
		let subscriptionSignal: AbortSignal | undefined;
		api.resumeGeneration.mockImplementation(({ signal }: { signal: AbortSignal }) => {
			subscriptionSignal = signal;
			return new Promise<void>((_resolve, reject) => {
				signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
			});
		});
		renderChatPage();
		await waitFor(() => expect(subscriptionSignal).toBeDefined());

		fireEvent.click(await screen.findByRole('button', { name: secondConversation.title }));

		await waitFor(() => expect(subscriptionSignal?.aborted).toBe(true));
		expect(api.stopGeneration).not.toHaveBeenCalled();

		fireEvent.click(await screen.findByRole('button', { name: conversation.title }));
		await waitFor(() => expect(api.resumeGeneration).toHaveBeenCalledTimes(2));
		expect(api.stopGeneration).not.toHaveBeenCalled();
	});

	it('ignores late deltas from an aborted initial stream after switching chats', async () => {
		const secondConversation = { ...conversation, id: 'conversation-late-delta', title: 'Другой чат' };
		api.listConversations.mockResolvedValue([conversation, secondConversation]);
		api.getConversation.mockImplementation(async (id: string) => ({
			...(id === conversation.id ? conversation : secondConversation),
			messages: [],
		}));
		api.getConversationGeneration.mockResolvedValue(null);
		let emit!: (event: StreamEvent) => void;
		let streamSignal!: AbortSignal;
		api.streamChat.mockImplementation(({ onEvent, signal }: { onEvent: (event: StreamEvent) => void; signal: AbortSignal }) => {
			emit = onEvent;
			streamSignal = signal;
			return new Promise<void>((_resolve, reject) => {
				signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
			});
		});
		renderChatPage();
		fireEvent.change(await screen.findByRole('textbox', { name: /введите запрос/i }), {
			target: { value: 'Начать поток' },
		});
		fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
		await waitFor(() => expect(api.streamChat).toHaveBeenCalled());
		emit({
			type: 'meta', conversationId: conversation.id, conversationTitle: conversation.title,
			userMessage: { id: 'late-user', role: 'user', content: 'Начать поток', status: 'done', attachments: [] },
			assistantMessageId: 'late-assistant', generationRunId: 'late-run', requestId: 'late-request',
		});

		fireEvent.click(await screen.findByRole('button', { name: secondConversation.title }));
		await waitFor(() => expect(streamSignal.aborted).toBe(true));
		emit({ type: 'delta', generationRunId: 'late-run', sequence: 1, content: 'ПОЗДНИЙ ФРАГМЕНТ' });

		const oldMessages = useChatStore.getState().messagesByConversation[conversation.id] ?? [];
		expect(oldMessages.find((message) => message.id === 'late-assistant')?.content).toBe('');
		expect(api.stopGeneration).not.toHaveBeenCalled();
	});
});
