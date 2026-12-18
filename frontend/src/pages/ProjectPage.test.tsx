import { render, screen } from '@testing-library/react';
import { MemoryRouter, Outlet, Route, Routes } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import { ProjectPage } from './ProjectPage';

function renderPage(path = '/projects/one') {
	return render(<MemoryRouter initialEntries={[path]}><Routes>
		<Route element={<Outlet context={{ projectRevision: 0 }} />}>
			<Route path="/projects/:projectId" element={<ProjectPage />} />
		</Route>
	</Routes></MemoryRouter>);
}

beforeEach(() => vi.restoreAllMocks());

it('loads the selected project from the route and shows archive state', async () => {
	const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ project: {
		id: 'one', name: 'Мой проект', archivedAt: '2026-01-01', createdAt: '', updatedAt: '',
	} }), { status: 200 }));
	renderPage();
	expect(screen.getByText('Загрузка проекта…')).toBeInTheDocument();
	expect(await screen.findByRole('heading', { name: 'Мой проект' })).toBeInTheDocument();
	expect(screen.getByText(/Проект в архиве/)).toBeInTheDocument();
	expect(fetchMock.mock.calls[0][0]).toBe('/api/projects/one');
});

it('shows a safe error for a deleted or inaccessible project', async () => {
	vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ error: {
		code: 'PROJECT_NOT_FOUND', message: 'Проект не найден',
	} }), { status: 404 }));
	renderPage('/projects/missing');
	expect(await screen.findByRole('alert')).toHaveTextContent('Проект не найден или недоступен');
	expect(screen.queryByRole('heading', { name: 'Мой проект' })).not.toBeInTheDocument();
});
