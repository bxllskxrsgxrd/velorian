import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { listConversations } from '../../api/chatApi';
import type { ConversationSummary } from '../../types/chat';
import { useDebounce } from '../../hooks/useDebounce';
import { reportError } from '../../utils/reportError';
import { MessageIcon, SearchIcon } from '../icons/AppIcons';
import { ModalDialog } from '../ui/ModalDialog/ModalDialog';
import './_conversationSearchDialog.scss';

type SearchLoad = { status: 'loading' | 'ready' | 'error'; conversations: ConversationSummary[] };

export function ConversationSearchDialog({ onClose, onSelect }: {
	onClose: () => void;
	onSelect: (id: string) => void;
}) {
	const [query, setQuery] = useState('');
	const [activeIndex, setActiveIndex] = useState(0);
	const [revision, setRevision] = useState(0);
	const [load, setLoad] = useState<SearchLoad>({ status: 'loading', conversations: [] });
	const debouncedQuery = useDebounce(query, 250);
	const inputRef = useRef<HTMLInputElement>(null);
	const listRef = useRef<HTMLDivElement>(null);
	const contentRef = useRef<HTMLDivElement>(null);
	const pending = query !== debouncedQuery;
	const normalizedQuery = debouncedQuery.trim().toLocaleLowerCase('ru');
	const results = useMemo(() => normalizedQuery
		? load.conversations.filter((item) => item.title.toLocaleLowerCase('ru').includes(normalizedQuery))
		: load.conversations.slice(0, 8), [load.conversations, normalizedQuery]);
	const visibleResults = !pending && load.status === 'ready' ? results : [];

	useEffect(() => {
		const controller = new AbortController();
		listConversations({ signal: controller.signal })
			.then((conversations) => {
				if (!controller.signal.aborted) setLoad({ status: 'ready', conversations });
			})
			.catch((error: unknown) => {
				if (controller.signal.aborted) return;
				reportError('CONVERSATION_SEARCH_LOAD_FAILED', error);
				setLoad({ status: 'error', conversations: [] });
			});
		return () => controller.abort();
	}, [revision]);

	useEffect(() => {
		if (pending) return;
		listRef.current?.querySelector<HTMLElement>(`[data-search-index="${activeIndex}"]`)?.scrollIntoView({ block: 'nearest' });
	}, [activeIndex, pending, visibleResults.length]);

	function select(index: number) {
		const conversation = visibleResults[index];
		if (!conversation) return;
		onSelect(conversation.id);
		onClose();
	}

	function handleKeyDown(event: KeyboardEvent<HTMLDivElement>) {
		if (event.key === 'Escape') {
			event.preventDefault();
			event.stopPropagation();
			onClose();
			return;
		}
		if (event.key === 'Tab') {
			const focusable = Array.from(contentRef.current?.querySelectorAll<HTMLElement>('input:not(:disabled), button:not(:disabled)') ?? []);
			if (!focusable.length) return;
			const first = focusable[0];
			const last = focusable[focusable.length - 1];
			if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
			else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
			return;
		}
		if (event.target !== inputRef.current) return;
		if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
			if (!visibleResults.length) return;
			event.preventDefault();
			setActiveIndex((index) => (index + (event.key === 'ArrowDown' ? 1 : -1) + visibleResults.length) % visibleResults.length);
		} else if (event.key === 'Enter' && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
			event.preventDefault();
			select(activeIndex);
		}
	}

	return <ModalDialog title="Поиск диалогов" className="conversation-search-dialog" confirmLabel="Закрыть" onClose={onClose} onConfirm={onClose}>
		<div className="conversation-search" ref={contentRef} onKeyDown={handleKeyDown}>
			<div className="conversation-search__header">
				<SearchIcon aria-hidden="true" />
				<input
					ref={inputRef}
					autoFocus
					type="search"
					role="combobox"
					aria-label="Поиск по диалогам"
					aria-controls="conversation-search-results"
					aria-expanded="true"
					aria-activedescendant={visibleResults[activeIndex] ? `conversation-search-result-${activeIndex}` : undefined}
					placeholder="Поиск по диалогам..."
					value={query}
					onChange={(event) => { setQuery(event.target.value); setActiveIndex(0); }}
				/>
				<button type="button" className="conversation-search__close" onClick={onClose} aria-label="Закрыть поиск (Esc)">Esc</button>
			</div>
			<div className="conversation-search__body">
				<h3>{query.trim() ? 'Результаты поиска' : 'Недавние диалоги'}</h3>
				{load.status === 'loading' && <p role="status">Загрузка диалогов…</p>}
				{load.status === 'error' && <div className="conversation-search__message" role="alert">Не удалось загрузить диалоги. <button type="button" onClick={() => { setLoad({ status: 'loading', conversations: [] }); setRevision((value) => value + 1); }}>Повторить</button></div>}
				{load.status === 'ready' && pending && <p role="status">Поиск…</p>}
				{load.status === 'ready' && !pending && !visibleResults.length && <p>{query.trim() ? 'Диалоги не найдены' : 'Диалогов пока нет'}</p>}
				<div id="conversation-search-results" className="conversation-search__results" role="listbox" aria-label="Диалоги" ref={listRef}>
					{visibleResults.map((item, index) => <button
						key={item.id}
						id={`conversation-search-result-${index}`}
						data-search-index={index}
						type="button"
						role="option"
						aria-selected={index === activeIndex}
						className={`conversation-search__result${index === activeIndex ? ' conversation-search__result--active' : ''}`}
						onMouseEnter={() => setActiveIndex(index)}
						onClick={() => select(index)}
					>
						<MessageIcon aria-hidden="true" />
						<span title={item.title}>{item.title}</span>
						{index === activeIndex && <kbd>Enter</kbd>}
					</button>)}
				</div>
			</div>
		</div>
	</ModalDialog>;
}
