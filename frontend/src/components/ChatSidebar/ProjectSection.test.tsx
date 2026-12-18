import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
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

beforeEach(() => {
	vi.clearAllMocks();
	api.listProjects.mockResolvedValue(page());
	api.createProject.mockResolvedValue(project);
	api.renameProject.mockResolvedValue(project);
	api.archiveProject.mockResolvedValue({ ...project, archivedAt: '2026-01-01' });
	api.restoreProject.mockResolvedValue(project);
	api.deleteProject.mockResolvedValue(undefined);
});

describe('ProjectSection', () => {
	it('shows active route, paginates server data, and opens archived projects', async () => {
		api.listProjects.mockResolvedValueOnce(page([project], 2)).mockResolvedValueOnce({ ...page([], 2), page: 2 }).mockResolvedValueOnce(page([{ ...project, archivedAt: '2026-01-01' }]));
		const handlers = props();
		render(<ProjectSection {...handlers} />);
		const item = await screen.findByRole('button', { name: 'Проект 😀' });
		expect(item).toHaveAttribute('aria-current', 'page');
		fireEvent.click(item);
		expect(handlers.onOpen).toHaveBeenCalledWith('p1');
		fireEvent.click(screen.getByRole('button', { name: 'Далее' }));
		await waitFor(() => expect(api.listProjects).toHaveBeenCalledWith(expect.objectContaining({ page: 2 })));
		fireEvent.click(screen.getByRole('button', { name: 'Архив проектов' }));
		await waitFor(() => expect(api.listProjects).toHaveBeenCalledWith(expect.objectContaining({ archived: true, page: 1 })));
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
