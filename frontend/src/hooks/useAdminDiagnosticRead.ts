import { useEffect, useState } from 'react';
import { ApiError } from '../api/httpClient';
import { useAuthStore } from '../stores/authStore';

export type DiagnosticRead<T> = { value?: T; error?: unknown } | null;

export function useAdminDiagnosticRead<T>(key: string, load: () => Promise<T>, reload: number): DiagnosticRead<T> {
	const actor = useAuthStore((state) => state.user);
	const requestKey = JSON.stringify([actor?.id, actor?.role, key, reload]);
	const [state, setState] = useState<{ key: string; actor: typeof actor; value?: T; error?: unknown } | null>(null);
	useEffect(() => {
		let active = true;
		if (!actor || !['admin', 'owner'].includes(actor.role)) return;
		const current = () => active && useAuthStore.getState().user === actor;
		load().then((value) => {
			if (current()) setState({ key: requestKey, actor, value });
		}).catch((error: unknown) => {
			if (!current()) return;
			setState({ key: requestKey, actor, error });
			if (error instanceof ApiError && error.status === 401) useAuthStore.getState().setUser(null);
		});
		return () => { active = false; };
	// The canonical key covers every server filter, cursor/page and refresh; actor identity also invalidates in-flight results.
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [requestKey, actor]);
	return state?.key === requestKey && state.actor === actor ? state : null;
}
