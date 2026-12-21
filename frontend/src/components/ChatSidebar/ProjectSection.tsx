import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '../../api/httpClient';
import {
	archiveProject, createProject, deleteProject, listProjects, renameProject, restoreProject,
	type Project,
} from '../../api/projectsApi';
import { ModalDialog } from '../ui/ModalDialog/ModalDialog';
import { ArchiveIcon, ChevronIcon, EditIcon, FolderIcon, MoreIcon, PlusIcon, TrashIcon, UndoIcon } from '../icons/AppIcons';
import { reportError } from '../../utils/reportError';
import './_projectSection.scss';

type ProjectAction = { type: 'create' } | { type: 'rename' | 'archive' | 'restore' | 'delete'; project: Project };
type LoadState = { key: string; projects: Project[]; loadedPage: number; totalPages: number; error?: string };
const COLLAPSED_STORAGE_KEY = 'velorian:projects-collapsed';

function initialCollapsed(): boolean {
	try { return window.localStorage.getItem(COLLAPSED_STORAGE_KEY) === 'true'; }
	catch { return false; }
}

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
	onChanged: (project?: Project) => void;
}) {
	const [archived, setArchived] = useState(false);
	const [collapsed, setCollapsed] = useState(initialCollapsed);
	const [page, setPage] = useState(1);
	const [revision, setRevision] = useState(0);
	useEffect(() => {
		const refresh = () => setRevision((value) => value + 1);
		window.addEventListener('velorian:project-changed', refresh);
		return () => window.removeEventListener('velorian:project-changed', refresh);
	}, []);
	const [load, setLoad] = useState<LoadState>({ key: '', projects: [], loadedPage: 0, totalPages: 1 });
	const [menuId, setMenuId] = useState<string | null>(null);
	const [menuAbove, setMenuAbove] = useState(false);
	const [action, setAction] = useState<ProjectAction | null>(null);
	const [name, setName] = useState('');
	const [error, setError] = useState<string | null>(null);
	const [busy, setBusy] = useState(false);
	const busyRef = useRef(false);
	const mutationRef = useRef<AbortController | null>(null);
	const sectionRef = useRef<HTMLElement>(null);
	const sentinelRef = useRef<HTMLDivElement>(null);
	const triggerRef = useRef<HTMLElement | null>(null);
	const key = `${archived}:${revision}`;
	const currentLoad = load.key === key ? load : undefined;
	const loading = !currentLoad || (page > currentLoad.loadedPage && !currentLoad.error);
	const hasMore = Boolean(currentLoad && currentLoad.loadedPage < currentLoad.totalPages);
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
				setLoad((previous) => {
					if (page === 1) return { key, projects: result.projects, loadedPage: 1, totalPages: result.totalPages };
					if (previous.key !== key || previous.loadedPage !== page - 1) return previous;
					const seen = new Set(previous.projects.map((project) => project.id));
					return { key, projects: [...previous.projects, ...result.projects.filter((project) => !seen.has(project.id))], loadedPage: page, totalPages: result.totalPages };
				});
			})
			.catch((cause: unknown) => {
				if (controller.signal.aborted) return;
				reportError('PROJECT_LIST_FAILED', cause);
				setLoad((previous) => previous.key === key
					? { ...previous, error: projectError(cause) }
					: { key, projects: [], loadedPage: 0, totalPages: 1, error: projectError(cause) });
			});
		return () => controller.abort();
	}, [archived, page, revision, key]);

	useEffect(() => {
		const sentinel = sentinelRef.current;
		if (collapsed || loading || !hasMore || !sentinel || typeof IntersectionObserver === 'undefined') return;
		const loadedPage = currentLoad?.loadedPage;
		let active = true;
		const observer = new IntersectionObserver(([entry]) => {
			if (active && entry.isIntersecting) setPage((current) => current === loadedPage ? current + 1 : current);
		}, { root: sectionRef.current?.closest('.chat-sidebar__conversations') ?? null });
		observer.observe(sentinel);
		return () => { active = false; observer.disconnect(); };
	}, [collapsed, loading, hasMore, currentLoad?.loadedPage]);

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

	function toggleCollapsed() {
		const next = !collapsed;
		setCollapsed(next);
		try { window.localStorage.setItem(COLLAPSED_STORAGE_KEY, String(next)); } catch { /* Storage is optional. */ }
		setMenuId(null);
	}

	function toggleArchive() {
		setArchived((current) => !current);
		setCollapsed(false);
		setPage(1);
		setRevision((current) => current + 1);
		setMenuId(null);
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
			let updatedProject: Project | undefined;
			if (action.type === 'create') updatedProject = await createProject(name.trim(), controller.signal);
			else if (action.type === 'rename') updatedProject = await renameProject(action.project.id, name.trim(), controller.signal);
			else if (action.type === 'archive') updatedProject = await archiveProject(action.project.id, controller.signal);
			else if (action.type === 'restore') updatedProject = await restoreProject(action.project.id, controller.signal);
			else await deleteProject(action.project.id, controller.signal);
			if (controller.signal.aborted) return;
			if (action.type === 'delete' && activeId === action.project.id) onDeleted(action.project.id);
			closeAction();
			setPage(1);
			setRevision((current) => current + 1);
			onChanged(updatedProject);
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
				<button className="project-section__toggle" type="button" aria-expanded={!collapsed} aria-controls="project-section-list" onClick={toggleCollapsed}>
					<strong>{archived ? 'Архив проектов' : 'Проекты'}</strong><ChevronIcon aria-hidden="true" className={collapsed ? 'project-section__chevron--down' : 'project-section__chevron--up'} />
				</button>
				<div className="project-section__actions">
					<button type="button" aria-label={archived ? 'Активные проекты' : 'Архив проектов'} title={archived ? 'Активные проекты' : 'Архив проектов'} onClick={toggleArchive}>{archived ? <UndoIcon /> : <ArchiveIcon />}</button>
					{!archived && <button type="button" aria-label="Создать проект" title="Создать проект" onClick={() => openAction({ type: 'create' })}><PlusIcon /></button>}
				</div>
			</div>
			<div id="project-section-list" className="project-section__list" aria-busy={loading} hidden={collapsed}>
				{loading && <p className="project-section__note">Загрузка проектов…</p>}
				{currentLoad?.error && <p className="project-section__error" role="alert">{currentLoad.error} <button type="button" onClick={() => { setPage(1); setRevision((current) => current + 1); }}>Повторить</button></p>}
				{!loading && !currentLoad?.error && currentLoad?.projects.length === 0 && <p className="project-section__note">{archived ? 'В архиве пока нет проектов' : 'Проектов пока нет'}</p>}
				{currentLoad?.projects.map((project) => <div key={project.id} className={`chat-sidebar__item${activeId === project.id ? ' chat-sidebar__item--active' : ''}`}>
					<button className="chat-sidebar__select" type="button" aria-current={activeId === project.id ? 'page' : undefined} onClick={() => onOpen(project.id)} title={project.name}><FolderIcon /><span>{project.name}</span></button>
					<button className="chat-sidebar__more" type="button" aria-label={`Действия с проектом «${project.name}»`} aria-expanded={menuId === project.id} onClick={(event) => {
						const viewport = event.currentTarget.closest('.chat-sidebar__conversations')?.getBoundingClientRect();
						const row = event.currentTarget.getBoundingClientRect();
						setMenuAbove(Boolean(viewport && viewport.bottom - row.bottom < 145 && row.top - viewport.top > viewport.bottom - row.bottom));
						setMenuId((current) => current === project.id ? null : project.id);
					}}><MoreIcon /></button>
					{menuId === project.id && <div className={`chat-sidebar__context-menu${menuAbove ? ' project-section__menu--above' : ''}`}>
						{project.archivedAt ? <>
							<button type="button" onClick={() => { setMenuId(null); onOpen(project.id); }}>Открыть для просмотра</button>
							<button type="button" onClick={() => openAction({ type: 'restore', project })}><UndoIcon />Восстановить</button>
						</> : <>
							<button type="button" onClick={() => openAction({ type: 'rename', project })}><EditIcon />Переименовать</button>
							<button type="button" onClick={() => openAction({ type: 'archive', project })}><ArchiveIcon />Архивировать</button>
						</>}
						<button type="button" className="chat-sidebar__danger" onClick={() => openAction({ type: 'delete', project })}><TrashIcon />Удалить</button>
					</div>}
				</div>)}
				{!loading && hasMore && !currentLoad?.error && <div className="project-section__sentinel" ref={sentinelRef} aria-hidden="true" />}
			</div>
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
