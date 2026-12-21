import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Outlet, Route, Routes, useNavigate, useLocation } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import { ProjectPage } from './ProjectPage';
import { ChatPage } from './ChatPage';
import { usePromptStore } from '../stores/promptStore';
import { useFilesStore } from '../stores/filesStore';

const api = vi.hoisted(() => ({ createConversation: vi.fn(), listConversations: vi.fn(), streamChat: vi.fn() }));
vi.mock('../api/chatApi', async (original) => ({ ...await original<object>(), ...api }));
vi.mock('../api/projectsApi', () => ({ getProject: vi.fn(async (id: string) => ({ id, name: `Project ${id}`, archivedAt: null, createdAt: '', updatedAt: '' })) }));
function Harness() {
	const navigate = useNavigate();
	const location = useLocation();
	return <><button onClick={() => navigate('/projects/one')}>Open A</button><button onClick={() => navigate('/projects/two')}>Open B</button><button onClick={() => navigate('/chat/new')}>Open plain</button><output data-testid="route">{location.pathname}</output><Outlet context={{ projectRevision: 0, onExport: vi.fn() }} /></>;
}
beforeEach(() => { vi.clearAllMocks(); usePromptStore.getState().reset(); useFilesStore.getState().reset(); api.listConversations.mockResolvedValue([]); api.streamChat.mockResolvedValue(undefined); });

it('P9: a late create response from project A must not navigate away from project B', async () => {
	let resolveCreate!: (value: { id: string; projectId: string; title: string; createdAt: string; updatedAt: string }) => void;
	api.createConversation.mockReturnValue(new Promise((resolve) => { resolveCreate = resolve; }));
	render(<MemoryRouter initialEntries={['/projects/one']}><Routes><Route element={<Harness />}><Route path="/projects/:projectId" element={<ProjectPage />} /><Route path="/chat/:chatId" element={<output>Unexpected chat navigation</output>} /></Route></Routes></MemoryRouter>);
	fireEvent.change(await screen.findByRole('textbox', { name: 'Введите запрос' }), { target: { value: 'Project A prompt' } });
	fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
	await waitFor(() => expect(api.createConversation).toHaveBeenCalledTimes(1));
	fireEvent.click(screen.getByRole('button', { name: 'Open B' }));
	await screen.findByRole('heading', { name: 'Project two' });
	await act(async () => { resolveCreate({ id: 'late-chat', projectId: 'one', title: 'A chat', createdAt: '', updatedAt: '' }); });
	expect(screen.getByTestId('route')).toHaveTextContent('/projects/two');
});

it('P9: a late create failure from project A must preserve the draft and files of project B', async () => {
	let rejectCreate!: (reason: Error) => void;
	api.createConversation.mockReturnValue(new Promise((_resolve, reject) => { rejectCreate = reject; }));
	render(<MemoryRouter initialEntries={['/projects/one']}><Routes><Route element={<Harness />}><Route path="/projects/:projectId" element={<ProjectPage />} /></Route></Routes></MemoryRouter>);
	fireEvent.change(await screen.findByRole('textbox', { name: 'Введите запрос' }), { target: { value: 'Project A prompt' } });
	act(() => useFilesStore.getState().addFiles([new File(['A'], 'a.txt', { type: 'text/plain' })]));
	fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
	await waitFor(() => expect(api.createConversation).toHaveBeenCalledTimes(1));
	fireEvent.click(screen.getByRole('button', { name: 'Open B' }));
	await screen.findByRole('heading', { name: 'Project two' });
	fireEvent.change(screen.getByRole('textbox', { name: 'Введите запрос' }), { target: { value: 'Project B draft' } });
	const fileB = new File(['B'], 'b.txt', { type: 'text/plain' });
	act(() => useFilesStore.getState().addFiles([fileB]));
	await act(async () => { rejectCreate(new Error('Synthetic create failure')); });
	expect.soft(screen.getByRole('textbox', { name: 'Введите запрос' })).toHaveValue('Project B draft');
	expect.soft(useFilesStore.getState().files.map((file) => file.name)).toEqual([fileB.name]);
});

it.each(['Open B', 'Open plain'])('restores a failed submission only to A after visiting %s', async (destination) => {
	let rejectCreate!: (reason: Error) => void;
	api.createConversation.mockReturnValue(new Promise((_resolve, reject) => { rejectCreate = reject; }));
	render(<MemoryRouter initialEntries={['/projects/one']}><Routes><Route element={<Harness />}><Route path="/projects/:projectId" element={<ProjectPage />} /><Route path="/chat/:chatId" element={<ChatPage />} /></Route></Routes></MemoryRouter>);
	fireEvent.change(await screen.findByRole('textbox', { name: 'Введите запрос' }), { target: { value: 'A failed prompt' } });
	const fileA = new File(['A'], 'a.txt', { type: 'text/plain' });
	act(() => useFilesStore.getState().addFiles([fileA]));
	fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
	await waitFor(() => expect(api.createConversation).toHaveBeenCalledTimes(1));
	fireEvent.click(screen.getByRole('button', { name: destination }));
	await screen.findByRole('heading', { name: destination === 'Open B' ? 'Project two' : 'Введи запрос' });
	fireEvent.change(screen.getByRole('textbox', { name: 'Введите запрос' }), { target: { value: 'New independent draft' } });
	await act(async () => rejectCreate(new Error('Synthetic failure')));
	expect(screen.getByRole('textbox', { name: 'Введите запрос' })).toHaveValue('New independent draft');
	expect(useFilesStore.getState().files).toEqual([]);
	fireEvent.click(screen.getByRole('button', { name: 'Open A' }));
	await screen.findByRole('heading', { name: 'Project one' });
	expect(screen.getByRole('textbox', { name: 'Введите запрос' })).toHaveValue('A failed prompt');
	expect(useFilesStore.getState().files).toEqual([fileA]);
});

it.each([false, true])('preserves the original submission across A → B → A, with newer edits: %s', async (edit) => {
	let rejectCreate!: (reason: Error) => void;
	api.createConversation.mockReturnValue(new Promise((_resolve, reject) => { rejectCreate = reject; }));
	render(<MemoryRouter initialEntries={['/projects/one']}><Routes><Route element={<Harness />}><Route path="/projects/:projectId" element={<ProjectPage />} /></Route></Routes></MemoryRouter>);
	fireEvent.change(await screen.findByRole('textbox', { name: 'Введите запрос' }), { target: { value: 'Original A' } });
	const file = new File(['A'], 'a.txt', { type: 'text/plain' });
	act(() => useFilesStore.getState().addFiles([file]));
	fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
	await waitFor(() => expect(api.createConversation).toHaveBeenCalledTimes(1));
	fireEvent.click(screen.getByRole('button', { name: 'Open B' }));
	await screen.findByRole('heading', { name: 'Project two' });
	fireEvent.click(screen.getByRole('button', { name: 'Open A' }));
	await screen.findByRole('heading', { name: 'Project one' });
	if (edit) {
		fireEvent.change(screen.getByRole('textbox', { name: 'Введите запрос' }), { target: { value: 'New A' } });
		act(() => useFilesStore.getState().addFiles([file]));
	}
	await act(async () => rejectCreate(new Error('Synthetic failure')));
	expect(screen.getByRole('textbox', { name: 'Введите запрос' })).toHaveValue(edit ? 'New A' : 'Original A');
	expect(useFilesStore.getState().files).toEqual([file]);
	if (edit) {
		fireEvent.click(screen.getByRole('button', { name: 'Восстановить черновик' }));
		expect(screen.getByRole('textbox', { name: 'Введите запрос' })).toHaveValue('Original A');
		expect(useFilesStore.getState().files).toEqual([file]);
		fireEvent.click(screen.getByRole('button', { name: 'Восстановить черновик' }));
		expect(screen.getByRole('textbox', { name: 'Введите запрос' })).toHaveValue('New A');
		expect(useFilesStore.getState().files).toEqual([file]);
	}
});

it('keeps an ordinary-chat failure out of a project draft', async () => {
	let rejectCreate!: (reason: Error) => void;
	api.createConversation.mockReturnValue(new Promise((_resolve, reject) => { rejectCreate = reject; }));
	render(<MemoryRouter initialEntries={['/chat/new']}><Routes><Route element={<Harness />}><Route path="/projects/:projectId" element={<ProjectPage />} /><Route path="/chat/:chatId" element={<ChatPage />} /></Route></Routes></MemoryRouter>);
	fireEvent.change(await screen.findByRole('textbox', { name: 'Введите запрос' }), { target: { value: 'Ordinary prompt' } });
	fireEvent.click(screen.getByRole('button', { name: 'Отправить сообщение' }));
	await waitFor(() => expect(api.createConversation).toHaveBeenCalledTimes(1));
	fireEvent.click(screen.getByRole('button', { name: 'Open B' }));
	await screen.findByRole('heading', { name: 'Project two' });
	fireEvent.change(screen.getByRole('textbox', { name: 'Введите запрос' }), { target: { value: 'B prompt' } });
	await act(async () => rejectCreate(new Error('Synthetic ordinary failure')));
	expect(screen.getByRole('textbox', { name: 'Введите запрос' })).toHaveValue('B prompt');
	fireEvent.click(screen.getByRole('button', { name: 'Open plain' }));
	await screen.findByRole('heading', { name: 'Введи запрос' });
	expect(screen.getByRole('textbox', { name: 'Введите запрос' })).toHaveValue('Ordinary prompt');
});
