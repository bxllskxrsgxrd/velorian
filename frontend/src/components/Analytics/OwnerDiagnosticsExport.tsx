import { useEffect, useRef, useState } from 'react';
import { DIAGNOSTICS_FILENAME, exportGenerationDiagnostics } from '../../api/diagnosticsExportApi';
import { ApiError } from '../../api/httpClient';
import { useAuthStore } from '../../stores/authStore';
import type { AuthUser } from '../../types/chat';
import { Button } from '../ui/Button/Button';

export function OwnerDiagnosticsExport({ runId }: { runId: string }) {
	const actor = useAuthStore((state) => state.user);
	if (actor?.role !== 'owner') return null;
	return <ExportAction key={`${actor.id}:${runId}`} runId={runId} actor={actor} />;
}

function ExportAction({ runId, actor }: { runId: string; actor: AuthUser }) {
	const active = useRef(false);
	const pending = useRef(false);
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState('');
	useEffect(() => { active.current = true; return () => { active.current = false; }; }, []);
	const current = () => active.current && useAuthStore.getState().user === actor;
	async function download() {
		if (pending.current) return;
		pending.current = true; setLoading(true); setError('');
		try {
			const blob = await exportGenerationDiagnostics(runId);
			if (!current()) return;
			const url = URL.createObjectURL(blob);
			const link = document.createElement('a');
			link.href = url; link.download = DIAGNOSTICS_FILENAME;
			document.body.append(link);
			try { link.click(); } finally { link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000); }
		} catch (cause) {
			if (!current()) return;
			const status = cause instanceof ApiError ? cause.status : null;
			if (status === 401) { useAuthStore.getState().setUser(null); return; }
			setError(status === 403 ? 'Экспорт доступен только владельцу.' : status === 404 ? 'Генерация не найдена.' : 'Не удалось подготовить экспорт. Попробуйте позже.');
		} finally {
			pending.current = false;
			if (active.current) setLoading(false);
		}
	}
	return <section className="profile-analytics__section" aria-label="Экспорт диагностики">
		<div className="profile-analytics__toolbar"><Button variant="outline" isLoading={loading} onClick={() => void download()}>Экспорт диагностики</Button></div>
		<p className="profile-analytics__security-note">Идентификаторы в JSON заменяются локальными псевдонимами. Полная анонимность не гарантируется: связи, модель и относительное время могут позволить сопоставить данные. Подготовка файла фиксируется в аудите.</p>
		{error && <p role="alert">{error}</p>}
	</section>;
}
