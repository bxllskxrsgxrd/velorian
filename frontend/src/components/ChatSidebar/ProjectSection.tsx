import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '../../api/httpClient';
import {
	archiveProject, createProject, deleteProject, listProjects, renameProject, restoreProject,
	type Project, type ProjectsPage,
} from '../../api/projectsApi';
import { ModalDialog } from '../ui/ModalDialog/ModalDialog';
import { EditIcon, MoreIcon, PlusIcon, TrashIcon, UndoIcon } from '../icons/AppIcons';
import { reportError } from '../../utils/reportError';
import './_projectSection.scss';

type ProjectAction = { type: 'create' } | { type: 'rename' | 'archive' | 'restore' | 'delete'; project: Project };
type LoadState = { key: string; data?: ProjectsPage; error?: string };

function projectError(error: unknown): string {
	if (error instanceof ApiError) {
		if (error.code === 'PROJECT_BUSY') return 'Дождитесь завершения активной работы в проекте и повторите действие.';
		if (error.code === 'PROJECT_NOT_EMPTY') return 'В проекте есть диалоги или память. Его можно архивировать.';
		if (error.code === 'PROJECT_ARCHIVED') return 'Архивный проект можно восстановить перед переименованием.';
		if (error.code === 'PROJECT_NOT_FOUND') return 'Проект не найден или недоступен.';
		return error.message;
	}
	return 'Не удалось выполнить действие. Проверьте соединение и повторите попытку.';
}

function validName(value: string): string | null {
	const name = value.trim();
	if (!name) return 'Введите название проекта.';
	if ([...name].length > 100) return 'Название не должно превышать 100 символов.';
	if (/[\p{Cc}\p{Zl}\p{Zp}]/u.test(value)) return 'Удалите управляющие символы и переносы строк.';
	return null;
}

export function ProjectSection({ activeId, onOpen, onDeleted, onChanged }: {
	activeId: string | null;
	onOpen: (id: string) => void;
	onDeleted: (id: string) => void;
	onChanged: () => void;
}) {
	const [archived, setArchived] = useState(false);
	const [page, setPage] = useState(1);
	const [revision, setRevision] = useState(0);
	const [load, setLoad] = useState<LoadState>({ key: '' });
	const [menuId, setMenuId] = useState<string | null>(null);
	const [menuAbove, setMenuAbove] = useState(false);
	const [action, setAction] = useState<ProjectAction | null>(null);
	const [name, setName] = useState('');
	const [error, setError] = useState<string | null>(null);
	const [busy, setBusy] = useState(false);
	const busyRef = useRef(false);
	const mutationRef = useRef<AbortController | null>(null);
	const sectionRef = useRef<HTMLElement>(null);
	const triggerRef = useRef<HTMLElement | null>(null);
	const key = `${archived}:${page}:${revision}`;
	const loading = load.key !== key;
	const data = loading ? undefined : load.data;
	const closeAction = useCallback(() => {
		setAction(null);
		requestAnimationFrame(() => {
			if (triggerRef.current?.isConnected) triggerRef.current.focus();
			else sectionRef.current?.querySelector<HTMLButtonElement>('button')?.focus();
		});
	}, []);

	useEffect(() => {
		const controller = new AbortController();
		listProjects({ archived, page, signal: controller.signal })
			.then((result) => {
				if (controller.signal.aborted) return;
				if (page > 1 && page > result.totalPages) setPage(Math.max(1, result.totalPages));
				else setLoad({ key, data: result });
			})
			.catch((cause: unknown) => {
				if (controller.signal.aborted) return;
				reportError('PROJECT_LIST_FAILED', cause);
				setLoad({ key, error: projectError(cause) });
			});
		return () => controller.abort();
	}, [archived, page, revision, key]);

	useEffect(() => () => mutationRef.current?.abort(), []);

	useEffect(() => {
		function onPointer(event: MouseEvent) {
			if (!sectionRef.current?.contains(event.target as Node)) setMenuId(null);
		}
		document.addEventListener('mousedown', onPointer);
		return () => document.removeEventListener('mousedown', onPointer);
	}, []);

	useEffect(() => {
		if (!action) return;
		function onEscape(event: KeyboardEvent) {
			if (event.key === 'Escape' && !busyRef.current) closeAction();
		}
		document.addEventListener('keydown', onEscape);
		return () => document.removeEventListener('keydown', onEscape);
	}, [action, closeAction]);

	function openAction(next: ProjectAction) {
		triggerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
		setMenuId(null);
		setName(next.type === 'rename' ? next.project.name : '');
		setError(null);
		setAction(next);
	}


	async function confirmAction() {
		if (!action || busyRef.current) return;
		if (action.type === 'create' || action.type === 'rename') {
			const invalid = validName(name);
			if (invalid) { setError(invalid); return; }
		}
		const controller = new AbortController();
		mutationRef.current = controller;
		busyRef.current = true;
		setBusy(true);
		setError(null);
		try {
			if (action.type === 'create') await createProject(name.trim(), controller.signal);
			else if (action.type === 'rename') await renameProject(action.project.id, name.trim(), controller.signal);
			else if (action.type === 'archive') await archiveProject(action.project.id, controller.signal);
			else if (action.type === 'restore') await restoreProject(action.project.id, controller.signal);
			else await deleteProject(action.project.id, controller.signal);
			if (controller.signal.aborted) return;
			if (action.type === 'delete' && activeId === action.project.id) onDeleted(action.project.id);
			closeAction();
			setPage(1);
			setRevision((current) => current + 1);
			onChanged();
		} catch (cause) {
			if (controller.signal.aborted) return;
			reportError('PROJECT_ACTION_FAILED', cause);
			setError(projectError(cause));
		} finally {
			if (!controller.signal.aborted) setBusy(false);
			busyRef.current = false;
			mutationRef.current = null;
		}
	}

	return <>
		<section className="project-section" ref={sectionRef} aria-label="Проекты">
			<div className="project-section__heading">
				<strong>{archived ? 'Архив проектов' : 'Проекты'}</strong>
				{!archived && <button type="button" aria-label="Создать проект" title="Создать проект" onClick={() => openAction({ type: 'create' })}><PlusIcon /></button>}
			</div>
			<div className={`project-section__list${(data?.projects.length ?? 0) > 6 ? ' project-section__list--scroll' : ''}`} aria-busy={loading}>
				{loading && <p className="project-section__note">Загрузка проектов…</p>}
				{!loading && load.error && <p className="project-section__error" role="alert">{load.error} <button type="button" onClick={() => setRevision((current) => current + 1)}>Повторить</button></p>}
				{data?.projects.length === 0 && <p className="project-section__note">{archived ? 'В архиве пока нет проектов' : 'Проектов пока нет'}</p>}
				{data?.projects.map((project) => <div key={project.id} className={`chat-sidebar__item${activeId === project.id ? ' chat-sidebar__item--active' : ''}`}>
					<button className="chat-sidebar__select" type="button" aria-current={activeId === project.id ? 'page' : undefined} onClick={() => onOpen(project.id)} title={project.name}><span>{project.name}</span></button>
					<button className="chat-sidebar__more" type="button" aria-label={`Действия с проектом «${project.name}»`} aria-expanded={menuId === project.id} onClick={(event) => {
						const listBottom = event.currentTarget.closest('.project-section__list')?.getBoundingClientRect().bottom ?? window.innerHeight;
						setMenuAbove((data?.projects.length ?? 0) > 6 && listBottom - event.currentTarget.getBoundingClientRect().bottom < 145);
						setMenuId((current) => current === project.id ? null : project.id);
					}}><MoreIcon /></button>
					{menuId === project.id && <div className={`chat-sidebar__context-menu${menuAbove ? ' project-section__menu--above' : ''}`}>
						{project.archivedAt ? <>
							<button type="button" onClick={() => { setMenuId(null); onOpen(project.id); }}>Открыть для просмотра</button>
							<button type="button" onClick={() => openAction({ type: 'restore', project })}><UndoIcon />Восстановить</button>
						</> : <>
							<button type="button" onClick={() => openAction({ type: 'rename', project })}><EditIcon />Переименовать</button>
							<button type="button" onClick={() => openAction({ type: 'archive', project })}>Архивировать</button>
						</>}
						<button type="button" className="chat-sidebar__danger" onClick={() => openAction({ type: 'delete', project })}><TrashIcon />Удалить</button>
					</div>}
				</div>)}
			</div>
			{data && data.totalPages > 1 && <div className="project-section__pagination">
				<button type="button" disabled={page === 1} onClick={() => setPage(page - 1)}>Назад</button>
				<span>Страница {page} из {data.totalPages}</span>
				<button type="button" disabled={page >= data.totalPages} onClick={() => setPage(page + 1)}>Далее</button>
			</div>}
			<button className="project-section__archive" type="button" onClick={() => { setArchived((current) => !current); setPage(1); setMenuId(null); }}>
				{archived ? 'Активные проекты' : 'Архив проектов'}
			</button>
		</section>
		{action && <ModalDialog
			title={action.type === 'create' ? 'Новый проект' : action.type === 'rename' ? 'Переименовать проект' : action.type === 'archive' ? 'Архивировать проект?' : action.type === 'restore' ? 'Восстановить проект?' : 'Удалить пустой проект?'}
			confirmLabel={busy ? 'Сохранение…' : action.type === 'create' ? 'Создать' : action.type === 'rename' ? 'Сохранить' : action.type === 'archive' ? 'Архивировать' : action.type === 'restore' ? 'Восстановить' : 'Удалить'}
			confirmDisabled={busy}
			closeDisabled={busy}
			danger={action.type === 'delete'}
			onClose={closeAction} onConfirm={() => void confirmAction()}
		>
			{action.type === 'create' || action.type === 'rename' ? <label className="project-section__field">Название проекта
				<input autoFocus value={name} onChange={(event) => { setName(event.target.value); setError(null); }} onKeyDown={(event) => { if (event.key === 'Enter') { event.preventDefault(); void confirmAction(); } }} aria-invalid={Boolean(error)} />
			</label> : <p>{action.type === 'delete' ? 'Удалить можно только проект без диалогов и памяти. Это действие нельзя отменить.' : action.type === 'archive' ? 'Проект и его данные останутся доступны для просмотра.' : 'Проект снова будет доступен для новых диалогов.'}</p>}
			{error && <p className="project-section__error" role="alert">{error}</p>}
		</ModalDialog>}
	</>;
}
