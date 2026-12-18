import { useEffect, useState } from 'react';
import { useOutletContext, useParams } from 'react-router-dom';
import { getProject, type Project } from '../api/projectsApi';
import { useUiStore } from '../stores/uiStore';
import { BurgerIcon } from '../components/icons/AppIcons';
import './_projectPage.scss';

type ProjectState = { id: string; revision: number; project?: Project; error?: string };

export function ProjectPage() {
	const { projectId = '' } = useParams();
	const { projectRevision } = useOutletContext<{ projectRevision: number }>();
	const [state, setState] = useState<ProjectState | null>(null);
	const setSidebarOpen = useUiStore((store) => store.setSidebarOpen);
	const ready = state?.id === projectId && state.revision === projectRevision;

	useEffect(() => {
		const controller = new AbortController();
		void (async () => {
			try {
				const project = await getProject(projectId, controller.signal);
				if (!controller.signal.aborted) setState({ id: projectId, revision: projectRevision, project });
			} catch (error) {
				if (controller.signal.aborted) return;
				setState({ id: projectId, revision: projectRevision, error: (error as { status?: number })?.status === 404
					? 'Проект не найден или недоступен.' : error instanceof Error ? error.message : 'Не удалось загрузить проект.' });
			}
		})();
		return () => controller.abort();
	}, [projectId, projectRevision]);

	return <main className="project-page" aria-label="Проект">
		<header className="project-page__header">
			<button className="project-page__menu" type="button" onClick={() => setSidebarOpen(true)} aria-label="Открыть меню"><BurgerIcon /></button>
			<span>Проект</span>
		</header>
		<div className="project-page__content">
			{!ready && <p role="status">Загрузка проекта…</p>}
			{ready && state.error && <p role="alert">{state.error}</p>}
			{ready && state.project && <>
				<h1>{state.project.name}</h1>
				<p>{state.project.archivedAt ? 'Проект в архиве. Его можно восстановить через меню.' : 'Здесь будут диалоги проекта.'}</p>
			</>}
		</div>
	</main>;
}
