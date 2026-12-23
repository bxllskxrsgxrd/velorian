import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { getAdminGenerations, getGenerationTimeline } from '../api/adminApi';
import { ApiError } from '../api/httpClient';
import { OwnerDiagnosticsExport } from '../components/Analytics/OwnerDiagnosticsExport';
import { AdminShell } from '../components/Admin/AdminShell';
import { AnalyticsState, StatCard } from '../components/Analytics/AnalyticsUi';
import { CursorPagination, DiagnosticEventContent, DiagnosticEventLinks, DiagnosticState, RunStatusBadge } from '../components/Analytics/DiagnosticUi';
import { Button } from '../components/ui/Button/Button';
import { useAdminDiagnosticRead } from '../hooks/useAdminDiagnosticRead';
import type { TimelinePage } from '../types/observability';
import { COMPLETENESS_REASONS, durationLabel } from '../utils/diagnosticLabels';
import { formatCost, formatLocalDate, formatMetric } from '../utils/profileAnalytics';
import './_profileAnalytics.scss';
import './_adminAnalytics.scss';
import './_adminObservability.scss';

function observedDuration(data: TimelinePage): number | null {
	const values = data.entries.filter(({ kind, event }) => kind === 'event' && event.event_type === 'GENERATION_STATE_CHANGED'
		&& event.generation_run_id === data.run.id && event.user_id === data.run.user_id && event.status === data.run.status
		&& ['completed', 'failed', 'stopped', 'interrupted'].includes(event.status)).map(({ event }) => event.metadata.run_elapsed_ms)
		.filter((value): value is number => typeof value === 'number' && Number.isFinite(value) && value >= 0);
	return values.length && values.every((value) => value === values[0]) ? values[0] : null;
}

export function AdminGenerationTimelinePage() {
	const { runId = '' } = useParams();
	// Route-keyed child discards the previous cursor chain even during A → B → A.
	return <TimelineView key={runId} runId={runId} />;
}

function TimelineView({ runId }: { runId: string }) {
	const [cursors, setCursors] = useState<Array<string | undefined>>([undefined]);
	const [index, setIndex] = useState(0);
	const [reload, setReload] = useState(0);
	const state = useAdminDiagnosticRead(`timeline:${runId}:${cursors[index] ?? ''}`, () => getGenerationTimeline(runId, { pageSize: 50, cursor: cursors[index] }), reload);
	const summary = useAdminDiagnosticRead(`run-summary:${runId}`, () => getAdminGenerations({ period: 'all', runId, page: 1, pageSize: 1 }), reload);
	function refresh() { setCursors([undefined]); setIndex(0); setReload((n) => n + 1); }
	const usage = summary?.value?.runs.find((run) => run.id === runId);
	const visibleState = summary?.error instanceof ApiError && [401, 403].includes(summary.error.status) ? { error: summary.error } : state;
	return <AdminShell section="generations" title="Generation Timeline" description="Подтверждённые события и причинные связи выбранного запуска">
		<div className="profile-analytics admin-analytics observability">
			<div className="observability__toolbar"><Link to="/admin/generations">Все генерации</Link><Button variant="outline" onClick={refresh}>Обновить</Button></div>
			<DiagnosticState state={visibleState} retry={refresh}>{(data) => <>
				<OwnerDiagnosticsExport runId={runId} />
				<dl className="profile-analytics__account-grid">
					<div><dt>GenerationRun</dt><dd><code>{data.run.id}</code></dd></div>
					<div><dt>Пользователь</dt><dd>{usage?.user?.login ?? data.run.user_id}</dd></div>
					<div><dt>Модель и провайдер</dt><dd>{data.run.model ?? 'Нет данных'} / {data.run.provider ?? 'Нет данных'}</dd></div>
					<div><dt>Статус</dt><dd><RunStatusBadge status={data.run.status} /></dd></div>
					<div><dt>Создана / начата</dt><dd>{formatLocalDate(data.run.created_at)} / {formatLocalDate(data.run.started_at)}</dd></div>
					<div><dt>Завершена</dt><dd>{formatLocalDate(data.run.finished_at)}</dd></div>
					{data.run.error_code && <div><dt>Код ошибки</dt><dd><code>{data.run.error_code}</code></dd></div>}
				</dl>
				<div className="profile-analytics__stats">
					<StatCard label="Продолжительность запуска" value={durationLabel(observedDuration(data))} detail="Измерение run_elapsed_ms на текущей странице" />
					<StatCard label="Токены провайдера" value={formatMetric(usage?.usage.totalTokens ?? null)} detail="Из зарегистрированных квитанций" />
					<StatCard label="Известная стоимость" value={formatCost(usage?.usage.knownCostUsd ?? null)} detail={usage ? `${usage.usage.unknownCostCount} квит. без стоимости` : 'Нет данных о квитанциях'} />
					<StatCard label="TTFT" value="См. AI-попытки" detail="Отдельно для каждого вызова, если измерено" />
				</div>
				{usage && <dl className="observability__measurements">
					<div><dt>Входные токены (квитанции)</dt><dd>{formatMetric(usage.usage.inputTokens)}</dd></div>
					<div><dt>Выходные токены (квитанции)</dt><dd>{formatMetric(usage.usage.outputTokens)}</dd></div>
					<div><dt>Cached токены (квитанции)</dt><dd>{formatMetric(usage.usage.cachedTokens)}</dd></div>
					<div><dt>Квитанции без полного usage</dt><dd>{usage.usage.unknownTokenCount}</dd></div>
				</dl>}
				{summary?.error != null && <p role="status">Сводка usage недоступна. Обновите страницу диагностики кнопкой «Обновить».</p>}
				<p className="profile-analytics__security-note">Метрики usage — известная часть зарегистрированных прямых квитанций. Отсутствие данных не означает нулевой расход. Оценки Context Builder показаны отдельно от токенов провайдера.</p>
				<section className="observability__completeness" aria-label="Полнота истории">
					<p>Полнота истории: <strong>{data.completeness.state}</strong>. Потеря событий: {data.completeness.confirmed_event_loss === null ? 'неизвестна' : data.completeness.confirmed_event_loss ? 'подтверждена' : 'не подтверждена'}.</p>
					<ul>{data.completeness.reasons.map((reason) => <li key={reason}>{COMPLETENESS_REASONS[reason] ?? 'Ограничение источника'}</li>)}</ul>
					<p>Снимок: {formatLocalDate(data.snapshot_at)}. Пагинация читает ограниченное окно, а не весь архив.</p>
					{!data.causal_order && <p>Причинный порядок содержит цикл. Серверный порядок сохранён; независимые события не доказывают последовательность выполнения.</p>}
					<details><summary>Состояние источников</summary><dl className="observability__measurements">{Object.entries(data.sources).map(([key, info]) => <div key={key}><dt>{key}</dt><dd>{info.state}; прочитано: {info.records_read}; некорректных: {info.invalid_records}; старых: {info.legacy_records}; лимит: {info.truncated ? 'достигнут' : 'не достигнут'}</dd></div>)}</dl></details>
				</section>
				{data.entries.length ? <ol className="observability__events" aria-label="События генерации">{data.entries.map((entry) => <li id={`event-${entry.event.event_id}`} key={entry.id} className="observability__event">
					<DiagnosticEventContent event={entry.event} />
					<p className="observability__event-meta">{entry.kind === 'usage_receipt' ? 'Каноническая квитанция usage' : 'Событие'} · {entry.sources.join(', ')} · {entry.link === 'direct_run' ? 'Прямая связь с run' : 'Подтверждённый корень операции'}</p>
					{entry.event.parent_event_id && <p className="observability__parent">Причинный предок: {data.entries.some((other) => other.kind === 'event' && other.event.event_id === entry.event.parent_event_id)
						? <a href={`#event-${encodeURIComponent(entry.event.parent_event_id)}`}>{entry.event.parent_event_id}</a> : <span>{entry.event.parent_event_id} (вне страницы)</span>}. {entry.ordering_evidence.includes('parent_event_id') ? 'Связь учтена сервером.' : 'Порядок не подтверждён этой связью.'}</p>}
					<DiagnosticEventLinks event={entry.event} />
				</li>)}</ol> : <AnalyticsState kind="empty">В доступном окне событий нет.</AnalyticsState>}
				<CursorPagination index={index} hasMore={data.has_more} onPrevious={() => setIndex((n) => n - 1)} onNext={() => { if (data.next_cursor) { setCursors([...cursors.slice(0, index + 1), data.next_cursor]); setIndex((n) => n + 1); } }} />
			</>}</DiagnosticState>
		</div>
	</AdminShell>;
}
