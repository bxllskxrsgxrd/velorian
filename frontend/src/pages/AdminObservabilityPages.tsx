import { useState } from 'react';
import { Link } from 'react-router-dom';
import { getAdminAgentActivity, getAdminGenerations, getAdminSecurity } from '../api/adminApi';
import { AdminShell } from '../components/Admin/AdminShell';
import { AnalyticsPagination, AnalyticsState, AnalyticsStatus } from '../components/Analytics/AnalyticsUi';
import { CursorPagination, DiagnosticEventContent, DiagnosticEventLinks, DiagnosticState, RunStatusBadge } from '../components/Analytics/DiagnosticUi';
import { Button } from '../components/ui/Button/Button';
import { CustomSelect } from '../components/ui/CustomSelect/CustomSelect';
import { useAdminDiagnosticRead } from '../hooks/useAdminDiagnosticRead';
import type { AgentFilters, GenerationFilters, RunStatus, SecurityFilters } from '../types/observability';
import { DIAGNOSTIC_LABELS, diagnosticLabel, durationLabel, RUN_LABELS } from '../utils/diagnosticLabels';
import { formatCost, formatLocalDate, formatMetric, PROFILE_PERIOD_OPTIONS } from '../utils/profileAnalytics';
import './_profileAnalytics.scss';
import './_adminAnalytics.scss';
import './_adminObservability.scss';

const PAGE_SIZE = 20;

export function AdminGenerationsPage() {
	const [filters, setFilters] = useState<GenerationFilters>({ period: '30d' });
	const [page, setPage] = useState(1);
	const [reload, setReload] = useState(0);
	const query = { ...filters, page, pageSize: PAGE_SIZE };
	const state = useAdminDiagnosticRead(JSON.stringify(query), () => getAdminGenerations(query), reload);
	function change(patch: Partial<GenerationFilters>) { setFilters({ ...filters, ...patch }); setPage(1); }
	return <AdminShell section="generations" title="Генерации" description="Состояние запусков и зарегистрированное использование AI">
		<div className="profile-analytics admin-analytics observability">
			<div className="profile-analytics__filters">
				<CustomSelect value={filters.period} options={PROFILE_PERIOD_OPTIONS} ariaLabel="Период" onChange={(period) => change({ period: period as GenerationFilters['period'] })} />
				{(['userId', 'provider', 'model'] as const).map((key) => <label key={key}>{({ userId: 'ID пользователя', provider: 'Провайдер', model: 'Модель' })[key]}<input value={filters[key] ?? ''} maxLength={key === 'model' ? 160 : 36} onChange={(e) => change({ [key]: e.target.value })} /></label>)}
				<CustomSelect value={filters.status ?? ''} options={[{ value: '', label: 'Все статусы' }, ...Object.entries(RUN_LABELS).map(([value, label]) => ({ value, label }))]} ariaLabel="Статус генерации" onChange={(status) => change({ status: status as RunStatus | '' })} />
			</div>
			<div className="profile-analytics__toolbar"><Button variant="outline" onClick={() => setReload((n) => n + 1)}>Обновить</Button></div>
			<p className="profile-analytics__security-note">Usage и стоимость — только зарегистрированные квитанции этого запуска. Известная сумма может быть частичной; отсутствие квитанции не означает отсутствие расхода.</p>
			<DiagnosticState state={state} retry={() => setReload((n) => n + 1)}>{(data) => <>
				{data.runs.length ? <div className="profile-analytics__table-wrap"><table className="profile-analytics__table"><caption className="observability__caption">Запуски генераций</caption><thead><tr>
					{['Запуск', 'Пользователь', 'Модель', 'Статус', 'Продолжительность', 'Usage', 'Стоимость', 'Ошибка'].map((label) => <th key={label} scope="col">{label}</th>)}
				</tr></thead><tbody>{data.runs.map((run) => <tr key={run.id}>
					<td data-label="Запуск"><Link to={`/admin/generations/${encodeURIComponent(run.id)}`}>{run.id}</Link><small>Создан: {formatLocalDate(run.createdAt)}</small><small>Старт: {formatLocalDate(run.startedAt)}</small></td>
					<td data-label="Пользователь">{run.user?.login ?? 'Неизвестен'}{run.user && <small>{run.user.id}</small>}</td>
					<td data-label="Модель">{run.model ?? 'Нет данных'}<small>{run.provider ?? 'Нет данных'}</small></td>
					<td data-label="Статус"><RunStatusBadge status={run.status} /></td>
					<td data-label="Продолжительность">{durationLabel(run.durationMs)}</td>
					<td data-label="Usage">{formatMetric(run.usage.totalTokens)}<small>Токены провайдера · {run.usage.requestCount} квит.</small>{run.usage.unknownTokenCount > 0 && <small>Частично: {run.usage.unknownTokenCount} без полного usage</small>}</td>
					<td data-label="Стоимость">{formatCost(run.usage.knownCostUsd)}{run.usage.unknownCostCount > 0 && <small>Частично: {run.usage.unknownCostCount} без стоимости</small>}</td>
					<td data-label="Ошибка">{run.errorCode ?? 'Нет данных'}</td>
				</tr>)}</tbody></table></div> : <AnalyticsState kind="empty">Генерации не найдены.</AnalyticsState>}
				<AnalyticsPagination page={data.page} totalPages={data.totalPages} onChange={setPage} />
			</>}</DiagnosticState>
		</div>
	</AdminShell>;
}

export function AdminAgentActivityPage() {
	const [filters, setFilters] = useState<AgentFilters>({ period: '30d' });
	const [cursors, setCursors] = useState<Array<string | undefined>>([undefined]);
	const [index, setIndex] = useState(0);
	const [reload, setReload] = useState(0);
	const query = { ...filters, pageSize: PAGE_SIZE, cursor: cursors[index] };
	const state = useAdminDiagnosticRead(JSON.stringify(query), () => getAdminAgentActivity(query), reload);
	function reset() { setCursors([undefined]); setIndex(0); }
	function change(patch: Partial<AgentFilters>) { setFilters({ ...filters, ...patch }); reset(); }
	function refresh() { reset(); setReload((n) => n + 1); }
	return <AdminShell section="agent" title="Действия агента" description="Context Builder, Memory, RAG и этапы AI-вызовов">
		<div className="profile-analytics admin-analytics observability">
			<div className="profile-analytics__filters">
				<CustomSelect value={filters.period} options={PROFILE_PERIOD_OPTIONS} ariaLabel="Период" onChange={(period) => change({ period: period as AgentFilters['period'] })} />
				<label>ID пользователя<input value={filters.userId ?? ''} maxLength={36} onChange={(e) => change({ userId: e.target.value })} /></label>
				<CustomSelect value={filters.eventType ?? ''} options={[{ value: '', label: 'Все события' }, ...Object.entries(DIAGNOSTIC_LABELS).filter(([key]) => !key.includes('.')).map(([value, label]) => ({ value, label }))]} ariaLabel="Тип события" onChange={(eventType) => change({ eventType })} />
				<CustomSelect value={filters.status ?? ''} options={[{ value: '', label: 'Все статусы' }, ...['started', 'success', 'error', 'cancelled', 'skipped'].map((value) => ({ value, label: ({ started: 'Начато', success: 'Успешно', error: 'Ошибка', cancelled: 'Отменено', skipped: 'Пропущено' })[value]! }))]} ariaLabel="Статус события" onChange={(status) => change({ status })} />
			</div>
			<div className="profile-analytics__toolbar"><Button variant="outline" onClick={refresh}>Обновить</Button></div>
			<p className="profile-analytics__security-note">Ограниченное окно технического журнала, до 768 KiB. Полнота истории неизвестна; старые события могут быть недоступны. Пагинация относится только к этому окну.</p>
			<DiagnosticState state={state} retry={refresh}>{(data) => <>
				<p>Полнота: <strong>{data.completeness}</strong>. Источник: {data.source.state}. Пропущено некорректных записей: {data.source.invalid_records}; старых: {data.source.legacy_records}. Конфликтов: {data.conflicts}.</p>
				{data.events.length ? <ul className="observability__events" aria-label="События агента">{data.events.map((event) => <li key={event.event_id} className="observability__event"><DiagnosticEventContent event={event} /><DiagnosticEventLinks event={event} /></li>)}</ul> : <AnalyticsState kind="empty">В доступном окне событий нет.</AnalyticsState>}
				<CursorPagination index={index} hasMore={data.has_more} onPrevious={() => setIndex((n) => n - 1)} onNext={() => { if (data.next_cursor) { setCursors([...cursors.slice(0, index + 1), data.next_cursor]); setIndex((n) => n + 1); } }} />
			</>}</DiagnosticState>
		</div>
	</AdminShell>;
}

export function AdminSecurityPage() {
	const [filters, setFilters] = useState<SecurityFilters>({ period: '30d' });
	const [page, setPage] = useState(1);
	const [reload, setReload] = useState(0);
	const query = { ...filters, page, pageSize: PAGE_SIZE };
	const state = useAdminDiagnosticRead(JSON.stringify(query), () => getAdminSecurity(query), reload);
	function change(patch: Partial<SecurityFilters>) { setFilters({ ...filters, ...patch }); setPage(1); }
	return <AdminShell section="security" title="Безопасность" description="Канонический аудит безопасности и изменений ролей">
		<div className="profile-analytics admin-analytics observability">
			<div className="profile-analytics__filters">
				<CustomSelect value={filters.period} options={PROFILE_PERIOD_OPTIONS} ariaLabel="Период" onChange={(period) => change({ period: period as SecurityFilters['period'] })} />
				{(['actorUserId', 'subjectUserId'] as const).map((key) => <label key={key}>{key === 'actorUserId' ? 'ID исполнителя' : 'ID субъекта'}<input value={filters[key] ?? ''} maxLength={36} onChange={(e) => change({ [key]: e.target.value })} /></label>)}
				<CustomSelect value={filters.eventType ?? ''} options={[{ value: '', label: 'Все события' }, ...Object.entries(DIAGNOSTIC_LABELS).filter(([key]) => key.startsWith('security.') || key === 'admin.role_changed').map(([value, label]) => ({ value, label }))]} ariaLabel="Тип события" onChange={(eventType) => change({ eventType })} />
				<CustomSelect value={filters.status ?? ''} options={[{ value: '', label: 'Все статусы' }, { value: 'success', label: 'Успешно' }, { value: 'denied', label: 'Отказ' }]} ariaLabel="Статус события" onChange={(status) => change({ status })} />
			</div>
			<div className="profile-analytics__toolbar"><Button variant="outline" onClick={() => setReload((n) => n + 1)}>Обновить</Button></div>
			<p className="profile-analytics__security-note">Исполнитель и субъект показаны отдельно. Неизвестная идентичность не восстанавливается по тексту запроса. Инфраструктурные отказы до backend сюда не входят.</p>
			<DiagnosticState state={state} retry={() => setReload((n) => n + 1)}>{(data) => <>
				{data.events.length ? <div className="profile-analytics__table-wrap"><table className="profile-analytics__table"><caption className="observability__caption">События безопасности</caption><thead><tr>{['Время', 'Действие', 'Исполнитель', 'Субъект', 'Статус', 'Код ошибки'].map((label) => <th key={label} scope="col">{label}</th>)}</tr></thead><tbody>{data.events.map((event) => <tr key={`${event.source}:${event.id}`}>
					<td data-label="Время">{formatLocalDate(event.createdAt)}</td><td data-label="Действие">{diagnosticLabel(event.eventType)}<small>{event.eventType}</small>{event.oldRole && <small>{event.oldRole} → {event.newRole}</small>}<small>{event.source}</small></td>
					<td data-label="Исполнитель">{event.actorUserId ?? 'Неизвестен'}<small>{event.actorType}</small></td><td data-label="Субъект">{event.subjectUserId ?? 'Неизвестен'}</td>
					<td data-label="Статус">{event.status === 'denied' ? <span className="analytics-ui__status analytics-ui__status--error">Отказ</span> : <AnalyticsStatus status={event.status} />}</td><td data-label="Код ошибки">{event.errorCode ?? 'Нет данных'}</td>
				</tr>)}</tbody></table></div> : <AnalyticsState kind="empty">События безопасности не найдены.</AnalyticsState>}
				<AnalyticsPagination page={data.page} totalPages={data.totalPages} onChange={setPage} />
			</>}</DiagnosticState>
		</div>
	</AdminShell>;
}
