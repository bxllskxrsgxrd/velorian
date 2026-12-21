import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import { AppLayout } from './AppLayout';
import { useFilesStore } from '../../stores/filesStore';
import { usePromptStore } from '../../stores/promptStore';

vi.mock('../../api/chatApi', () => ({ listConversations: vi.fn().mockResolvedValue([]), deleteConversation: vi.fn(), renameConversation: vi.fn() }));
vi.mock('../ChatSidebar/ChatSidebar', () => ({ ChatSidebar: ({ onOpenProject, onSelect, onNew }: { onOpenProject: (id: string) => void; onSelect: (id: string) => void; onNew: () => void }) => <nav>
	<button onClick={() => onOpenProject('one')}>Проект один</button><button onClick={() => onOpenProject('two')}>Проект два</button><button onClick={() => onSelect('chat-one')}>Диалог</button><button onClick={onNew}>Новый чат</button>
</nav> }));

function DraftProbe() {
	const location = useLocation();
	const value = usePromptStore((state) => state.value);
	const files = useFilesStore((state) => state.files);
	return <main><output data-testid="route">{location.pathname}</output><textarea aria-label="Черновик" value={value} onChange={(event) => usePromptStore.getState().setValue(event.target.value)} /><button onClick={() => useFilesStore.getState().addFiles([new File(['a'], 'one.txt', { type: 'text/plain' })])}>Добавить файл</button><output data-testid="files">{files.map((file) => file.name).join(',')}</output></main>;
}

beforeEach(() => { usePromptStore.getState().reset(); useFilesStore.getState().reset(); });

it('keeps drafts and attachments separate while switching projects and chats', () => {
	render(<MemoryRouter initialEntries={['/projects/one']}><Routes><Route element={<AppLayout user={{ id: 'user', email: 'user@example.com', login: 'user', role: 'user' }} onLogout={vi.fn()} />}>
		<Route path="/projects/:projectId" element={<DraftProbe />} /><Route path="/chat/:chatId" element={<DraftProbe />} />
	</Route></Routes></MemoryRouter>);
	fireEvent.change(screen.getByRole('textbox', { name: 'Черновик' }), { target: { value: 'Первый проект' } });
	fireEvent.click(screen.getByRole('button', { name: 'Добавить файл' }));
	fireEvent.click(screen.getByRole('button', { name: 'Проект два' }));
	expect(screen.getByTestId('route')).toHaveTextContent('/projects/two');
	expect(screen.getByRole('textbox', { name: 'Черновик' })).toHaveValue('');
	expect(screen.getByTestId('files')).toHaveTextContent('');
	fireEvent.change(screen.getByRole('textbox', { name: 'Черновик' }), { target: { value: 'Второй проект' } });
	fireEvent.click(screen.getByRole('button', { name: 'Диалог' }));
	expect(screen.getByRole('textbox', { name: 'Черновик' })).toHaveValue('');
	fireEvent.click(screen.getByRole('button', { name: 'Проект один' }));
	expect(screen.getByRole('textbox', { name: 'Черновик' })).toHaveValue('Первый проект');
	expect(screen.getByTestId('files')).toHaveTextContent('one.txt');
});
