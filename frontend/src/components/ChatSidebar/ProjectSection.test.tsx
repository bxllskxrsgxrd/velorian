import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/httpClient';
import type { Project } from '../../api/projectsApi';
import { ProjectSection } from './ProjectSection';

const api = vi.hoisted(() => ({
	listProjects: vi.fn(), createProject: vi.fn(), renameProject: vi.fn(), archiveProject: vi.fn(),
	restoreProject: vi.fn(), deleteProject: vi.fn(),
}));
vi.mock('../../api/projectsApi', () => api);

const project: Project = { id: 'p1', name: 'Проект 😀', createdAt: '', updatedAt: '', archivedAt: null };
const page = (projects = [project], totalPages = 1) => ({ projects, page: 1, pageSize: 20, total: projects.length, totalPages });
const props = () => ({ activeId: 'p1', onOpen: vi.fn(), onDeleted: vi.fn(), onChanged: vi.fn() });
const observers: MockIntersectionObserver[] = [];

class MockIntersectionObserver {
	readonly observe = vi.fn();
	readonly disconnect = vi.fn();
	private callback: IntersectionObserverCallback;
	readonly options?: IntersectionObserverInit;
	constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
		this.callback = callback;
		this.options = options;
		observers.push(this);
	}
	trigger() { this.callback([{ isIntersecting: true } as IntersectionObserverEntry], this as unknown as IntersectionObserver); }
}

beforeEach(() => {
	vi.clearAllMocks();
	window.localStorage.clear();
	observers.length = 0;
	vi.stubGlobal('IntersectionObserver', MockIntersectionObserver);
	api.listProjects.mockResolvedValue(page());
	api.createProject.mockResolvedValue(project);
	api.renameProject.mockResolvedValue(project);
	api.archiveProject.mockResolvedValue({ ...project, archivedAt: '2026-01-01' });
	api.restoreProject.mockResolvedValue(project);
	api.deleteProject.mockResolvedValue(undefined);
});
afterEach(() => vi.unstubAllGlobals());

describe('ProjectSection', () => {
	it('shows active route, automatically loads another page, and opens archived projects', async () => {
		const second = { ...project, id: 'p2', name: 'Второй проект' };
		api.listProjects.mockResolvedValueOnce(page([project], 2)).mockResolvedValueOnce({ ...page([project, second], 2), page: 2 }).mockResolvedValueOnce(page([{ ...project, archivedAt: '2026-01-01' }]));
		const handlers = props();
		render(<ProjectSection {...handlers} />);
		const item = await screen.findByRole('button', { name: 'Проект 😀' });
		expect(item).toHaveAttribute('aria-current', 'page');
		fireEvent.click(item);
		expect(handlers.onOpen).toHaveBeenCalledWith('p1');
		await waitFor(() => expect(observers.length).toBeGreaterThan(0));
		observers.at(-1)?.trigger();
		observers.at(-1)?.trigger();
		await waitFor(() => expect(api.listProjects).toHaveBeenCalledWith(expect.objectContaining({ page: 2 })));
		expect(await screen.findByRole('button', { name: 'Второй проект' })).toBeInTheDocument();
		expect(screen.getAllByRole('button', { name: 'Проект 😀' })).toHaveLength(1);
		expect(api.listProjects).toHaveBeenCalledTimes(2);
		fireEvent.click(screen.getByRole('button', { name: 'Архив проектов' }));
		await waitFor(() => expect(api.listProjects).toHaveBeenCalledWith(expect.objectContaining({ archived: true, page: 1 })));
		expect(screen.queryByRole('button', { name: 'Создать проект' })).not.toBeInTheDocument();
		expect(screen.getByRole('button', { name: 'Активные проекты' })).toBeInTheDocument();
	});

	it('persists collapse, keeps heading actions usable, and expands when archive opens', async () => {
		const view = render(<ProjectSection {...props()} />);
		await screen.findByRole('button', { name: 'Проект 😀' });
		const toggle = screen.getByRole('button', { name: 'Проекты' });
		expect(toggle).toHaveAttribute('aria-expanded', 'true');
		fireEvent.click(toggle);
		expect(toggle).toHaveAttribute('aria-expanded', 'false');
		expect(screen.queryByRole('button', { name: 'Проект 😀' })).not.toBeInTheDocument();
		expect(window.localStorage.getItem('velorian:projects-collapsed')).toBe('true');
		view.unmount();
		render(<ProjectSection {...props()} />);
		expect(screen.getByRole('button', { name: 'Проекты' })).toHaveAttribute('aria-expanded', 'false');
		fireEvent.click(screen.getByRole('button', { name: 'Архив проектов' }));
		expect(screen.getByRole('button', { name: 'Архив проектов' })).toHaveAttribute('aria-expanded', 'true');
		expect(screen.queryByRole('button', { name: 'Создать проект' })).not.toBeInTheDocument();
	});

	it('creates with Enter, rejects invalid names, and prevents duplicate submission', async () => {
		let release!: (value: typeof project) => void;
		api.createProject.mockReturnValue(new Promise((resolve) => { release = resolve; }));
		const handlers = props();
		render(<ProjectSection {...handlers} />);
		await screen.findByRole('button', { name: 'Проект 😀' });
		fireEvent.click(screen.getByRole('button', { name: 'Создать проект' }));
		const input = screen.getByRole('textbox', { name: 'Название проекта' });
		fireEvent.keyDown(input, { key: 'Enter' });
		expect(screen.getByRole('alert')).toHaveTextContent('Введите название');
		fireEvent.change(input, { target: { value: 'Новый 😀' } });
		fireEvent.keyDown(input, { key: 'Enter' });
		fireEvent.keyDown(input, { key: 'Enter' });
		expect(api.createProject).toHaveBeenCalledTimes(1);
		release(project);
		await waitFor(() => expect(handlers.onChanged).toHaveBeenCalledOnce());
	});

	it('renames and archives through confirmation, keeping list until success', async () => {
		const handlers = props();
		render(<ProjectSection {...handlers} />);
		await screen.findByRole('button', { name: 'Проект 😀' });
		fireEvent.click(screen.getByRole('button', { name: /Действия с проектом/ }));
		fireEvent.click(screen.getByRole('button', { name: 'Переименовать' }));
		fireEvent.change(screen.getByRole('textbox', { name: 'Название проекта' }), { target: { value: 'Новое имя' } });
		fireEvent.click(screen.getByRole('button', { name: 'Сохранить' }));
		await waitFor(() => expect(api.renameProject).toHaveBeenCalledWith('p1', 'Новое имя', expect.any(AbortSignal)));
		await screen.findByRole('button', { name: 'Проект 😀' });
		fireEvent.click(screen.getByRole('button', { name: /Действия с проектом/ }));
		fireEvent.click(screen.getByRole('button', { name: 'Архивировать' }));
		expect(api.archiveProject).not.toHaveBeenCalled();
		fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Архивировать' }));
		await waitFor(() => expect(api.archiveProject).toHaveBeenCalledOnce());
	});

	it('explains busy and nonempty errors without removing the project', async () => {
		api.archiveProject.mockRejectedValue(new ApiError('PROJECT_BUSY', 409));
		api.deleteProject.mockRejectedValue(new ApiError('PROJECT_NOT_EMPTY', 409));
		render(<ProjectSection {...props()} />);
		await screen.findByRole('button', { name: 'Проект 😀' });
		fireEvent.click(screen.getByRole('button', { name: /Действия с проектом/ }));
		fireEvent.click(screen.getByRole('button', { name: 'Архивировать' }));
		fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Архивировать' }));
		expect(await screen.findByRole('alert')).toHaveTextContent('Дождитесь завершения');
		fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Отмена' }));
		fireEvent.click(screen.getByRole('button', { name: /Действия с проектом/ }));
		fireEvent.click(screen.getByRole('button', { name: 'Удалить' }));
		fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Удалить' }));
		expect(await screen.findByRole('alert')).toHaveTextContent('можно архивировать');
		expect(screen.getByRole('button', { name: 'Проект 😀' })).toBeInTheDocument();
	});

	it('deletes only after server success and restores archived projects', async () => {
		let release!: () => void;
		api.deleteProject.mockReturnValue(new Promise<void>((resolve) => { release = resolve; }));
		const handlers = props();
		render(<ProjectSection {...handlers} />);
		await screen.findByRole('button', { name: 'Проект 😀' });
		fireEvent.click(screen.getByRole('button', { name: /Действия с проектом/ }));
		fireEvent.click(screen.getByRole('button', { name: 'Удалить' }));
		fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Удалить' }));
		expect(handlers.onDeleted).not.toHaveBeenCalled();
		release();
		await waitFor(() => expect(handlers.onDeleted).toHaveBeenCalledWith('p1'));
		api.listProjects.mockResolvedValue(page([{ ...project, archivedAt: '2026-01-01' }]));
		fireEvent.click(screen.getByRole('button', { name: 'Архив проектов' }));
		await screen.findByRole('button', { name: 'Проект 😀' });
		fireEvent.click(screen.getByRole('button', { name: /Действия с проектом/ }));
		fireEvent.click(screen.getByRole('button', { name: 'Восстановить' }));
		fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Восстановить' }));
		await waitFor(() => expect(api.restoreProject).toHaveBeenCalledOnce());
	});

	it('shows empty and loading errors and ignores stale requests', async () => {
		let release!: (value: ReturnType<typeof page>) => void;
		api.listProjects.mockReturnValueOnce(new Promise((resolve) => { release = resolve; })).mockResolvedValueOnce(page([]));
		render(<ProjectSection {...props()} />);
		expect(screen.getByText('Загрузка проектов…')).toBeInTheDocument();
		fireEvent.click(screen.getByRole('button', { name: 'Архив проектов' }));
		expect(await screen.findByText('В архиве пока нет проектов')).toBeInTheDocument();
		release(page());
		expect(screen.queryByRole('button', { name: 'Проект 😀' })).not.toBeInTheDocument();
	});

	it('shows a list error with an explicit retry', async () => {
		api.listProjects.mockRejectedValueOnce(new ApiError('NETWORK_ERROR', 0)).mockResolvedValueOnce(page());
		render(<ProjectSection {...props()} />);
		expect(await screen.findByRole('alert')).toHaveTextContent('Проверьте подключение');
		fireEvent.click(screen.getByRole('button', { name: 'Повторить' }));
		expect(await screen.findByRole('button', { name: 'Проект 😀' })).toBeInTheDocument();
	});
});
