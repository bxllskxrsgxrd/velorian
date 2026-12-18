import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ConversationSearchDialog } from './ConversationSearchDialog';

const api = vi.hoisted(() => ({ listConversations: vi.fn() }));
vi.mock('../../api/chatApi', () => api);

const ordinary = { id: 'plain', title: 'Обычный диалог', projectId: null, updatedAt: '2026-02-01' };
const project = { id: 'project', title: 'Проектный диалог', projectId: 'p1', updatedAt: '2026-01-01' };

beforeEach(() => {
	api.listConversations.mockReset().mockResolvedValue([ordinary, project]);
});
afterEach(() => vi.useRealTimers());

describe('ConversationSearchDialog', () => {
	it('loads all accessible conversations and opens a project chat with the existing route callback', async () => {
		const onSelect = vi.fn();
		const onClose = vi.fn();
		render(<ConversationSearchDialog onClose={onClose} onSelect={onSelect} />);
		expect(await screen.findByText('Недавние диалоги')).toBeInTheDocument();
		expect(await screen.findByRole('option', { name: /Проектный диалог/ })).toBeInTheDocument();
		expect(api.listConversations).toHaveBeenCalledWith({ signal: expect.any(AbortSignal) });
		fireEvent.click(screen.getByRole('option', { name: /Проектный диалог/ }));
		expect(onSelect).toHaveBeenCalledWith('project');
		expect(onClose).toHaveBeenCalledOnce();
	});

	it('navigates with arrows and Enter, but ignores Enter during IME composition', async () => {
		const onSelect = vi.fn();
		render(<ConversationSearchDialog onClose={vi.fn()} onSelect={onSelect} />);
		await screen.findByRole('option', { name: /Обычный диалог/ });
		const input = screen.getByRole('combobox', { name: 'Поиск по диалогам' });
		fireEvent.keyDown(input, { key: 'ArrowDown' });
		expect(screen.getByRole('option', { name: /Проектный диалог/ })).toHaveAttribute('aria-selected', 'true');
		fireEvent.keyDown(input, { key: 'Enter', isComposing: true });
		expect(onSelect).not.toHaveBeenCalled();
		fireEvent.keyDown(input, { key: 'Enter' });
		expect(onSelect).toHaveBeenCalledWith('project');
	});

	it('hides old results during debounce and shows no matches for a new query', async () => {
		render(<ConversationSearchDialog onClose={vi.fn()} onSelect={vi.fn()} />);
		await screen.findByRole('option', { name: /Обычный диалог/ });
		vi.useFakeTimers();
		fireEvent.change(screen.getByRole('combobox'), { target: { value: 'несуществующий' } });
		expect(screen.queryByRole('option', { name: /Обычный диалог/ })).not.toBeInTheDocument();
		act(() => vi.advanceTimersByTime(250));
		expect(screen.getByText('Диалоги не найдены')).toBeInTheDocument();
	});

	it('filters both ordinary and project chats by the existing title match', async () => {
		render(<ConversationSearchDialog onClose={vi.fn()} onSelect={vi.fn()} />);
		await screen.findByRole('option', { name: /Обычный диалог/ });
		vi.useFakeTimers();
		fireEvent.change(screen.getByRole('combobox'), { target: { value: 'пРоЕкТнЫй' } });
		act(() => vi.advanceTimersByTime(250));
		expect(screen.getByRole('option', { name: /Проектный диалог/ })).toBeInTheDocument();
		expect(screen.queryByRole('option', { name: /Обычный диалог/ })).not.toBeInTheDocument();
	});

	it('shows load failure and retries without using stale data', async () => {
		api.listConversations.mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce([ordinary]);
		render(<ConversationSearchDialog onClose={vi.fn()} onSelect={vi.fn()} />);
		expect(await screen.findByRole('alert')).toHaveTextContent('Не удалось загрузить диалоги');
		fireEvent.click(screen.getByRole('button', { name: 'Повторить' }));
		expect(await screen.findByRole('option', { name: /Обычный диалог/ })).toBeInTheDocument();
	});

	it('aborts a pending list request on unmount and closes on Escape or backdrop', async () => {
		let release!: (items: typeof ordinary[]) => void;
		api.listConversations.mockReturnValue(new Promise((resolve) => { release = resolve; }));
		const onClose = vi.fn();
		const view = render(<ConversationSearchDialog onClose={onClose} onSelect={vi.fn()} />);
		fireEvent.keyDown(screen.getByRole('combobox'), { key: 'Escape' });
		expect(onClose).toHaveBeenCalledOnce();
		fireEvent.mouseDown(view.container.querySelector('.modal-dialog')!);
		expect(onClose).toHaveBeenCalledTimes(2);
		const signal = api.listConversations.mock.calls[0][0].signal as AbortSignal;
		view.unmount();
		expect(signal.aborted).toBe(true);
		release([ordinary]);
		await waitFor(() => expect(signal.aborted).toBe(true));
	});
});
