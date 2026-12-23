import { useEffect, useId, useRef, useState } from 'react';
import { useConversationsStore } from '../../stores/conversationsStore';
import { useUiStore } from '../../stores/uiStore';
import { ConversationMenu } from '../ChatSidebar/ConversationMenu';
import { ChevronIcon, NewChatIcon, SidebarIcon } from '../icons/AppIcons';
import './_mobileChatNavbar.scss';

export function MobileChatNavbar({ conversationId, onNew }: { conversationId: string | null; onNew: () => void }) {
	const conversation = useConversationsStore((state) => state.conversations.find((item) => item.id === conversationId));
	const sidebarOpen = useUiStore((state) => state.isSidebarOpen);
	const setSidebarOpen = useUiStore((state) => state.setSidebarOpen);
	const [menuOpen, setMenuOpen] = useState(false);
	const titleRef = useRef<HTMLButtonElement>(null);
	const menuWrapRef = useRef<HTMLDivElement>(null);
	const menuId = useId();
	const title = conversation?.title || (conversationId ? 'Диалог' : 'Новый чат');
	const canOpenMenu = Boolean(conversation && !conversation.deletedAt);

	useEffect(() => {
		if (!menuOpen || !canOpenMenu) return;
		menuWrapRef.current?.querySelector<HTMLButtonElement>('.chat-sidebar__context-menu button')?.focus();
		function onOutsideClick(event: MouseEvent) {
			if (!menuWrapRef.current?.contains(event.target as Node)) setMenuOpen(false);
		}
		function onEscape(event: KeyboardEvent) {
			if (event.key !== 'Escape') return;
			setMenuOpen(false);
			titleRef.current?.focus();
		}
		document.addEventListener('mousedown', onOutsideClick);
		document.addEventListener('keydown', onEscape);
		return () => {
			document.removeEventListener('mousedown', onOutsideClick);
			document.removeEventListener('keydown', onEscape);
		};
	}, [menuOpen, canOpenMenu]);

	return (
		<nav className="mobile-chat-navbar" aria-label="Навигация чата">
			<button className="mobile-chat-navbar__icon" type="button" aria-label={sidebarOpen ? 'Закрыть историю' : 'Открыть историю'} aria-expanded={sidebarOpen} onClick={() => setSidebarOpen(!sidebarOpen)}>
				<SidebarIcon size={20} aria-hidden="true" />
			</button>
			<button className="mobile-chat-navbar__icon" type="button" title="Новый чат" aria-label="Новый чат" onClick={onNew}>
				<NewChatIcon size={20} aria-hidden="true" />
			</button>
			<div className="mobile-chat-navbar__heading" ref={menuWrapRef}>
				{canOpenMenu ? (
					<button className="mobile-chat-navbar__title" ref={titleRef} type="button" aria-label={`Действия с чатом «${title}»`} aria-expanded={menuOpen} aria-controls={menuOpen ? menuId : undefined} onClick={() => setMenuOpen((open) => !open)}>
						<span>{title}</span><ChevronIcon size={14} aria-hidden="true" />
					</button>
				) : <span className="mobile-chat-navbar__title"><span>{title}</span></span>}
				{menuOpen && canOpenMenu && conversation && <ConversationMenu id={menuId} conversation={conversation} onSelect={() => setMenuOpen(false)} />}
			</div>
		</nav>
	);
}
