import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Outlet, Route, Routes, useLocation } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import { setCsrfToken } from '../api/httpClient';
import { useFilesStore } from '../stores/filesStore';
import { usePromptStore } from '../stores/promptStore';
import { ProjectPage } from './ProjectPage';
import { ChatPage } from './ChatPage';

const project = { id: 'one', name: 'Проект один', archivedAt: null, createdAt: '', updatedAt: '' };
const conversation = { id: 'chat-one', title: 'Первый диалог', projectId: 'one', createdAt: '2026-01-01', updatedAt: '2026-01-02' };
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
function Location() { return <output data-testid="location">{useLocation().pathname}</output>; }
function renderPage(path = '/projects/one') {
	return render(<MemoryRouter initialEntries={[path]}><Routes><Route element={<Outlet context={{ projectRevision: 0, onExport: vi.fn() }} />}>
		<Route path="/projects/:projectId" element={<ProjectPage />} />
		<Route path="/chat/:chatId" element={<><Location /><ChatPage /></>} />
	</Route></Routes></MemoryRouter>);
}

beforeEach(() => { vi.restoreAllMocks(); usePromptStore.getState().reset(); useFilesStore.getState().reset(); setCsrfToken('test'); });

it('loads only project conversations in server order and opens one', async () => {
	const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
		const url = String(input);
		if (url === '/api/projects/one') return json({ project });
		if (url === '/api/conversations?projectId=one') return json({ conversations: [conversation, { ...conversation, id: 'other', title: 'Другой', projectId: 'two' }] });
		if (url === '/api/conversations/chat-one') return json({ conversation: { ...conversation, messages: [] } });
		if (url === '/api/conversations/chat-one/generation') return json({ generation: null });
		return json({ models: [] });
	});
	renderPage();
	const row = (await screen.findByText('Первый диалог')).closest('button')!;
	expect(screen.queryByText('Другой')).not.toBeInTheDocument();
	expect(fetchMock.mock.calls.some(([url]) => url === '/api/conversations?projectId=one')).toBe(true);
	fireEvent.click(row);
	expect(await screen.findByTestId('location')).toHaveTextContent('/chat/chat-one');
});

it('creates one project conversation for a double submit and sends the first prompt', async () => {
	const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
		const url = String(input);
		if (url === '/api/projects/one') return json({ project });
		if (url === '/api/conversations?projectId=one') return json({ conversations: [] });
		if (url === '/api/conversations' && init?.method === 'POST') return json({ conversation }, 201);
		if (url === '/api/conversations/chat-one/stream') return new Response('', { status: 200 });
		if (url === '/api/conversations/chat-one') return json({ conversation: { ...conversation, messages: [] } });
		if (url === '/api/conversations/chat-one/generation') return json({ generation: null });
		return json({ models: [] });
	});
	renderPage();
	const input = await screen.findByRole('textbox', { name: 'Введите запрос' });
	fireEvent.change(input, { target: { value: 'Первый запрос' } });
	const send = screen.getByRole('button', { name: 'Отправить сообщение' });
	fireEvent.click(send); fireEvent.click(send);
	await waitFor(() => expect(fetchMock.mock.calls.filter(([url, init]) => url === '/api/conversations' && init?.method === 'POST')).toHaveLength(1));
	const create = fetchMock.mock.calls.find(([url, init]) => url === '/api/conversations' && init?.method === 'POST')!;
	expect(JSON.parse(String(create[1]?.body)).projectId).toBe('one');
	await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => url === '/api/conversations/chat-one/stream')).toBe(true));
	expect(await screen.findByTestId('location')).toHaveTextContent('/chat/chat-one');
});

it('keeps an archived project readable and disables new messages', async () => {
	vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
		const url = String(input);
		if (url === '/api/projects/one') return json({ project: { ...project, archivedAt: '2026-01-03' } });
		if (url === '/api/conversations?projectId=one') return json({ conversations: [conversation] });
		return json({ models: [] });
	});
	renderPage();
	expect(await screen.findByText('Первый диалог')).toBeInTheDocument();
	expect(screen.getByRole('textbox', { name: 'Введите запрос' })).toBeDisabled();
	expect(screen.getByRole('button', { name: 'Восстановить проект' })).toBeInTheDocument();
});
