import type { ConversationSummary } from '../../types/chat';
import { useSidebarStore } from '../../stores/sidebarStore';
import { EditIcon, TrashIcon } from '../icons/AppIcons';

export function ConversationMenu({ conversation, id, onSelect }: {
	conversation: ConversationSummary;
	id?: string;
	onSelect?: () => void;
}) {
	const openDialog = useSidebarStore((state) => state.openDialog);

	function select(type: 'rename' | 'delete') {
		openDialog(type, conversation);
		onSelect?.();
	}

	return (
		<div id={id} className="chat-sidebar__context-menu" role="group" aria-label="Действия с текущим чатом">
			<button type="button" onClick={() => select('rename')}>
				<EditIcon />Переименовать
			</button>
			<button className="chat-sidebar__danger" type="button" onClick={() => select('delete')}>
				<TrashIcon />В корзину
			</button>
		</div>
	);
}
