import { useEffect, useState } from 'react';
import { useNavigate, useOutletContext, useParams } from 'react-router-dom';
import { deleteConversation, listConversations, renameConversation } from '../api/chatApi';
import { getProject, restoreProject, type Project } from '../api/projectsApi';
import type { ConversationSummary } from '../types/chat';
import { useConversationsStore } from '../stores/conversationsStore';
import { useUiStore } from '../stores/uiStore';
import { BurgerIcon, MoreIcon } from '../components/icons/AppIcons';
import { ModalDialog } from '../components/ui/ModalDialog/ModalDialog';
import { ChatPage } from './ChatPage';
import './_projectPage.scss';
import type { ProjectContext } from '../types/projectContext';

type ProjectState = { id: string; project?: Project; error?: string };
type ListState = { id: string; items?: ConversationSummary[]; error?: string };

export function ProjectPage() {
	const { projectId = '' } = useParams();
	const { projectUpdates, onProjectLoaded } = useOutletContext<ProjectContext>();
	const navigate = useNavigate();
	const [state, setState] = useState<ProjectState | null>(null);
	const [list, setList] = useState<ListState | null>(null);
	const [menuId, setMenuId] = useState<string | null>(null);
	const [dialog, setDialog] = useState<{ type: 'rename' | 'delete'; item: ConversationSummary } | null>(null);
	const [title, setTitle] = useState('');
	const [busy, setBusy] = useState(false);
	const [actionError, setActionError] = useState('');
	const [listRevision, setListRevision] = useState(0);
	const setSidebarOpen = useUiStore((store) => store.setSidebarOpen);
	const upsertConversation = useConversationsStore((store) => store.upsertConversation);
	const removeConversation = useConversationsStore((store) => store.removeConversation);
	const ready = state?.id === projectId;

	useEffect(() => {
		const controller = new AbortController();
		void getProject(projectId, controller.signal).then((project) => {
			if (controller.signal.aborted) return;
			setState({ id: projectId, project });
			onProjectLoaded?.(project);
		}).catch((error: unknown) => {
			if (controller.signal.aborted) return;
			setState({ id: projectId, error: (error as { status?: number })?.status === 404
				? 'Проект не найден или недоступен.' : error instanceof Error ? error.message : 'Не удалось загрузить проект.' });
		});
		return () => controller.abort();
	}, [projectId, onProjectLoaded]);

	useEffect(() => {
		if (!ready || !state.project) return;
		const controller = new AbortController();
		void listConversations({ projectId, signal: controller.signal }).then((items) => {
			if (!controller.signal.aborted) setList({ id: projectId, items: items.filter((item) => item.projectId === projectId) });
		}).catch((error: unknown) => {
			if (!controller.signal.aborted) setList({ id: projectId, error: error instanceof Error ? error.message : 'Не удалось загрузить диалоги.' });
		});
		return () => controller.abort();
	}, [projectId, ready, state?.project, listRevision]);

	async function confirmAction() {
		if (!dialog || busy) return;
		setBusy(true);
		setActionError('');
		try {
			if (dialog.type === 'rename') {
				if (title.trim() && title.trim() !== dialog.item.title) {
					const updated = await renameConversation(dialog.item.id, title.trim());
					upsertConversation(updated);
				}
			} else {
				await deleteConversation(dialog.item.id);
				removeConversation(dialog.item.id);
			}
			setDialog(null);
			setListRevision((value) => value + 1);
		} catch (error) {
			setActionError(error instanceof Error ? error.message : 'Не удалось выполнить действие.');
		} finally { setBusy(false); }
	}

	async function restore() {
		if (!state?.project || busy) return;
		setBusy(true);
		setActionError('');
		try {
			const project = await restoreProject(projectId);
			setState({ id: projectId, project });
			onProjectLoaded?.(project);
			window.dispatchEvent(new Event('velorian:project-changed'));
		} catch (error) {
			setActionError(error instanceof Error ? error.message : 'Не удалось восстановить проект.');
		} finally { setBusy(false); }
	}

	if (!ready || state.error) return <main className="project-page" aria-label="Проект">
		<header className="project-page__header"><button className="project-page__menu" type="button" onClick={() => setSidebarOpen(true)} aria-label="Открыть меню"><BurgerIcon /></button><span>Проект</span></header>
		<div className="project-page__content">{!ready ? <p role="status">Загрузка проекта…</p> : <p role="alert">{state.error}</p>}</div>
	</main>;

	const project = projectUpdates?.[projectId] ?? state.project!;
	return <>
		<ChatPage workspace={{ project, history: <div className="project-history" aria-label="Диалоги проекта">
			{list?.id !== projectId && <p role="status">Загрузка диалогов…</p>}
			{list?.id === projectId && list.error && <p role="alert">{list.error} <button type="button" onClick={() => setListRevision((value) => value + 1)}>Повторить</button></p>}
			{list?.id === projectId && list.items?.length === 0 && <p>Диалогов пока нет</p>}
			{list?.id === projectId && list.items?.map((item) => <div className="project-history__row" key={item.id}>
				<button type="button" className="project-history__link" onClick={() => navigate(`/chat/${encodeURIComponent(item.id)}`)}><span title={item.title}>{item.title}</span><time dateTime={item.updatedAt}>{new Date(item.updatedAt).toLocaleDateString('ru-RU')}</time></button>
				<button type="button" className="project-history__more" onClick={() => setMenuId(menuId === item.id ? null : item.id)} aria-label={`Действия с чатом «${item.title}»`} aria-expanded={menuId === item.id}><MoreIcon /></button>
				{menuId === item.id && <div className="project-history__menu"><button type="button" onClick={() => { setDialog({ type: 'rename', item }); setTitle(item.title); setMenuId(null); }}>Переименовать</button><button type="button" onClick={() => { setDialog({ type: 'delete', item }); setMenuId(null); }}>Удалить</button></div>}
			</div>)}
		</div> }} />
		{project.archivedAt && <button className="project-page__restore" type="button" disabled={busy} onClick={() => void restore()}>Восстановить проект</button>}
		{actionError && <p className="project-page__action-error" role="alert">{actionError}</p>}
		{dialog && <ModalDialog title={dialog.type === 'rename' ? 'Переименовать чат' : 'Удалить чат'} confirmLabel={dialog.type === 'rename' ? 'Сохранить' : 'Удалить'} danger={dialog.type === 'delete'} confirmDisabled={busy || (dialog.type === 'rename' && !title.trim())} onConfirm={() => void confirmAction()} onClose={() => setDialog(null)}>
			{dialog.type === 'rename' ? <input aria-label="Название чата" value={title} onChange={(event) => setTitle(event.target.value)} maxLength={100} /> : <p>Чат «{dialog.item.title}» будет перемещён в корзину</p>}
		</ModalDialog>}
	</>;
}
