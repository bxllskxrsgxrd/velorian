import { create } from 'zustand';
import type { SearchMode } from '../types/chat';
import { useFilesStore } from './filesStore';
import { resolveStateValue, type StateValue } from './storeTypes';

export type Draft = { value: string; searchMode: SearchMode; files: File[]; revision: number; filesRevision: number };
export type DraftSubmission = { key: string; epoch: number; cleared: Draft; draft: Draft; id: string };
type Recovery = Draft & { id: string };
type PromptStore = {
	value: string;
	searchMode: SearchMode;
	isMultiline: boolean;
	revision: number;
	epoch: number;
	draftKey: string | null;
	drafts: Record<string, Draft>;
	recoveries: Record<string, Recovery[]>;
	setValue: (value: StateValue<string>) => void;
	setSearchMode: (mode: SearchMode) => void;
	setMultiline: (multiline: boolean) => void;
	reset: () => void;
	restore: (value: string, searchMode: SearchMode) => void;
	activateDraft: (key: string) => void;
	discardDraft: (key: string) => void;
	captureDraft: () => Draft;
	restoreSubmission: (submission: DraftSubmission) => void;
	recoverDraft: (key: string) => void;
};

export const usePromptStore = create<PromptStore>((set, get) => {
	const captureDraft = (): Draft => {
		const state = get();
		const files = useFilesStore.getState();
		return { value: state.value, searchMode: state.searchMode, revision: state.revision, files: [...files.files], filesRevision: files.revision };
	};
	const apply = (draft: Draft) => {
		useFilesStore.setState({ files: [...draft.files], revision: draft.filesRevision, fileError: null });
		set({ value: draft.value, searchMode: draft.searchMode, revision: draft.revision, isMultiline: false });
	};
	return {
		value: '', searchMode: 'none', isMultiline: false, revision: 0, epoch: 0, draftKey: null, drafts: {}, recoveries: {},
		setValue: (value) => set((state) => ({ value: resolveStateValue(value, state.value), revision: state.revision + 1 })),
		setSearchMode: (searchMode) => set((state) => ({ searchMode, revision: state.revision + 1 })),
		setMultiline: (isMultiline) => set({ isMultiline }),
		reset: () => set((state) => ({ value: '', searchMode: 'none', isMultiline: false, revision: state.revision + 1, epoch: state.epoch + 1, draftKey: null, drafts: {}, recoveries: {} })),
		restore: (value, searchMode) => set((state) => ({ value, searchMode, revision: state.revision + 1 })),
		captureDraft,
		activateDraft: (key) => {
			const state = get();
			if (state.draftKey === key) return;
			if (state.draftKey === null) { set({ draftKey: key }); return; }
			const drafts = { ...state.drafts, [state.draftKey]: captureDraft() };
			const next = drafts[key] ?? { value: '', searchMode: 'none', files: [], revision: 0, filesRevision: 0 };
			set({ drafts, draftKey: key });
			apply(next);
		},
		discardDraft: (key) => {
			const empty: Draft = { value: '', searchMode: 'none', files: [], revision: get().revision + 1, filesRevision: useFilesStore.getState().revision + 1 };
			set((state) => ({ drafts: { ...state.drafts, [key]: empty }, recoveries: { ...state.recoveries, [key]: [] } }));
			if (get().draftKey === key) apply(empty);
		},
		restoreSubmission: ({ key, epoch, cleared, draft, id }) => {
			const state = get();
			if (state.epoch !== epoch) return;
			const current = state.draftKey === key ? captureDraft() : state.drafts[key];
			if (current && current.revision === cleared.revision && current.filesRevision === cleared.filesRevision) {
				const restored = { ...draft, revision: current.revision + 1, filesRevision: current.filesRevision + 1 };
				set({ drafts: { ...state.drafts, [key]: restored } });
				if (state.draftKey === key) apply(restored);
			} else if (!state.recoveries[key]?.some((item) => item.id === id)) {
				set({ recoveries: { ...state.recoveries, [key]: [...(state.recoveries[key] ?? []), { ...draft, id }] } });
			}
		},
		recoverDraft: (key) => {
			const state = get();
			const [draft, ...rest] = state.recoveries[key] ?? [];
			if (!draft || state.draftKey !== key) return;
			const current = captureDraft();
			if (current.value || current.files.length) rest.push({ ...current, id: crypto.randomUUID() });
			set({ recoveries: { ...state.recoveries, [key]: rest } });
			apply({ ...draft, revision: current.revision + 1, filesRevision: current.filesRevision + 1 });
		},
	};
});
