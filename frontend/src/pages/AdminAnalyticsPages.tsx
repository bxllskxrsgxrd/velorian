import { useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { ApiError } from '../api/httpClient';
import { getAdminActivity, getAdminUsage, getAdminUsageEvents, getAdminUsageUsers } from '../api/adminApi';
import { getCurrentUser } from '../api/chatApi';
import { AdminShell } from '../components/Admin/AdminShell';
import { RoleBadge } from '../components/RoleBadge/RoleBadge';
import { AnalyticsPagination, AnalyticsState, AnalyticsStatus, StatCard } from '../components/Analytics/AnalyticsUi';
import { CustomSelect } from '../components/ui/CustomSelect/CustomSelect';
import { useAuthStore } from '../stores/authStore';
import type { AdminActivityEvents, AdminUsageEvents, AdminUsageFilters, AdminUsageSummary, AdminUsageUsers } from '../types/adminAnalytics';
import type { ProfilePeriod, UsageStatus } from '../types/profile';
import { ACTIVITY_EVENT_OPTIONS, activityEventLabel, activityResourceLabel } from '../utils/activityEventLabels';
import { formatCost, formatLocalDate, formatMetric, PROFILE_PERIOD_OPTIONS, purposeLabel } from '../utils/profileAnalytics';
import { reportError } from '../utils/reportError';
import './_profileAnalytics.scss';
import './_adminAnalytics.scss';

const PAGE_SIZE = 20;
const STATUS_OPTIONS = [{ value: '', label: 'Все статусы' }, { value: 'success', label: 'Успешно' },
	{ value: 'error', label: 'Ошибка' }, { value: 'cancelled', label: 'Отменено' }];

function useAdminRead<T>(key: string, load: () => Promise<T>, reload: number) {
	const navigate = useNavigate();
	const actor = useAuthStore((state) => state.user);
	const [state, setState] = useState<{ key: string; actor: typeof actor; value?: T; error?: unknown } | null>(null);
	const requestKey = JSON.stringify([key, reload, actor?.id, actor?.role]);
	useEffect(() => {
		let active = true;
		const current = () => active && useAuthStore.getState().user === actor;
		load().then((value) => { if (current()) setState({ key: requestKey, actor, value }); }).catch((error: unknown) => {
			if (!current()) return;
			setState({ key: requestKey, actor, error });
			if (error instanceof ApiError && error.status === 401) {
				useAuthStore.getState().setUser(null);
			} else if (error instanceof ApiError && error.status === 403) {
				void getCurrentUser().then((user) => { if (useAuthStore.getState().user === actor) useAuthStore.getState().setUser(user); })
					.catch(() => { if (useAuthStore.getState().user === actor) useAuthStore.getState().setUser(null); });
				navigate('/chat/new', { replace: true });
			} else if (!(error instanceof ApiError && error.status === 404)) {
				reportError('ADMIN_ANALYTICS_LOAD_FAILED', error);
			}
		});
		return () => { active = false; };
	// A canonical key represents every server-side filter and page; old responses cannot match it.
	// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [requestKey, actor]);
	return state?.key === requestKey && state.actor === actor ? state : null;
}

function ViewState<T>({ state, retry, empty, children }: {
	state: { value?: T; error?: unknown } | null; retry: () => void; empty?: boolean; children: (value: T) => React.ReactNode;
}) {
	if (!state) return <AnalyticsState kind="loading">Загрузка данных…</AnalyticsState>;
	if (state.error) return <AnalyticsState kind="error" onRetry={retry}>{state.error instanceof ApiError && state.error.status === 404 ? 'Пользователь не найден.' : 'Не удалось загрузить данные.'}</AnalyticsState>;
	if (!state.value || empty) return <AnalyticsState kind="empty">Данных за выбранный период нет.</AnalyticsState>;
	return children(state.value);
}

function UserLink({ user, area }: { user: { id: string; login: string } | null; area: 'usage' | 'activity' }) {
	return user ? <Link to={`/admin/users/${encodeURIComponent(user.id)}/${area}`} aria-label={`Аналитика ${user.login}`}>{user.login}</Link> : <span>Пользователь удалён</span>;
}

function UsageView({ userId }: { userId?: string }) {
	const [period, setPeriod] = useState<ProfilePeriod>('30d');
	const [provider, setProvider] = useState('');
	const [model, setModel] = useState('');
	const [purpose, setPurpose] = useState('');
	const [status, setStatus] = useState<UsageStatus | ''>('');
	const [eventsPage, setEventsPage] = useState(1);
	const [usersPage, setUsersPage] = useState(1);
	const [reload, setReload] = useState(0);
	const filters: AdminUsageFilters = { period, userId, provider, model, purpose, status };
	const filterKey = JSON.stringify(filters);
	const summary = useAdminRead<AdminUsageSummary>(`summary:${filterKey}`, () => getAdminUsage(filters), reload);
	const users = useAdminRead<AdminUsageUsers>(`users:${filterKey}:${usersPage}`, () => userId ? Promise.resolve({ users: [], page: 1, pageSize: PAGE_SIZE, total: 0, totalPages: 0 }) : getAdminUsageUsers({ ...filters, page: usersPage, pageSize: PAGE_SIZE }), reload);
	const events = useAdminRead<AdminUsageEvents>(`events:${filterKey}:${eventsPage}`, () => getAdminUsageEvents({ ...filters, page: eventsPage, pageSize: PAGE_SIZE }), reload);
	function changeFilter(setter: (value: string) => void, value: string) { setEventsPage(1); setUsersPage(1); setter(value); }
	const blocked = summary?.error instanceof ApiError && [401, 403, 404].includes(summary.error.status);
	return <AdminShell section="usage" title="Использование AI" description={userId ? 'Статистика выбранного пользователя' : 'Общая статистика AI-вызовов'}>
		<div className="profile-analytics admin-analytics">
			{userId && <p><Link to="/admin/usage">Общая аналитика</Link>{' · '}<Link to={`/admin/users/${encodeURIComponent(userId)}/activity`}>Активность пользователя</Link></p>}
			<div className="profile-analytics__filters">
				{([[provider, setProvider, 'Провайдер'], [model, setModel, 'Модель'], [purpose, setPurpose, 'Тип запроса']] as const).map(([value, setter, label]) => <label key={label}>{label}<input aria-label={label} value={value} onChange={(e) => changeFilter(setter, e.target.value)} /></label>)}
				<CustomSelect value={period} options={PROFILE_PERIOD_OPTIONS} onChange={(value) => changeFilter((next) => setPeriod(next as ProfilePeriod), value)} ariaLabel="Период статистики" />
				<CustomSelect value={status} options={STATUS_OPTIONS} onChange={(value) => changeFilter((next) => setStatus(next as UsageStatus | ''), value)} ariaLabel="Фильтр по статусу" />
			</div>
			<ViewState state={summary} retry={() => setReload((n) => n + 1)}>{(data) => <>
				<div className="profile-analytics__stats">
					<StatCard label="AI-запросы" value={formatMetric(data.totals.requestCount)} detail={`${data.totals.successCount} успешно · ${data.totals.errorCount} ошибок · ${data.totals.cancelledCount} отменено`} />
					<StatCard label="Входные токены" value={formatMetric(data.totals.inputTokens)} />
					<StatCard label="Выходные токены" value={formatMetric(data.totals.outputTokens)} />
					<StatCard label="Всего токенов" value={formatMetric(data.totals.totalTokens)} detail={`Cached: ${formatMetric(data.totals.cachedTokens)} · ${data.totals.unknownTokenCount} выз. без usage`} />
					<StatCard label="Ориентировочные расходы" value={formatCost(data.totals.knownCostUsd)} detail={data.totals.unknownCostCount ? `${data.totals.unknownCostCount} выз. без данных о стоимости` : undefined} />
				</div>
				<section className="profile-analytics__section"><h3>Использование моделей</h3>{data.models.length ? <div className="profile-analytics__table-wrap"><table className="profile-analytics__table"><thead><tr><th>Модель</th><th>Провайдер</th><th>Запросы</th><th>Токены</th><th>Стоимость</th></tr></thead><tbody>{data.models.map((row) => <tr key={`${row.provider}:${row.model}`}><td>{row.model}</td><td>{row.provider}</td><td>{formatMetric(row.requestCount)}</td><td>{formatMetric(row.totalTokens)}</td><td>{formatCost(row.knownCostUsd)}{row.unknownCostCount > 0 && <small> Частично</small>}</td></tr>)}</tbody></table></div> : <AnalyticsState kind="empty">Вызовов нет.</AnalyticsState>}</section>
				<section className="profile-analytics__section"><h3>Распределение по типам</h3>{data.purposes.length ? <div className="profile-analytics__table-wrap"><table className="profile-analytics__table"><thead><tr><th>Тип</th><th>Запросы</th><th>Токены</th><th>Стоимость</th></tr></thead><tbody>{data.purposes.map((row) => <tr key={row.purpose}><td>{purposeLabel(row.purpose)}</td><td>{formatMetric(row.requestCount)}</td><td>{formatMetric(row.totalTokens)}</td><td>{formatCost(row.knownCostUsd)}{row.unknownCostCount > 0 && <small> Частично</small>}</td></tr>)}</tbody></table></div> : <AnalyticsState kind="empty">Данных по типам нет.</AnalyticsState>}</section>
			</>}</ViewState>
			{!blocked && !userId && <section className="profile-analytics__section"><h3>Пользователи</h3><ViewState state={users} retry={() => setReload((n) => n + 1)}>{(data) => data.users.length ? <><div className="profile-analytics__table-wrap"><table className="profile-analytics__table"><thead><tr><th>Пользователь</th><th>Роль</th><th>AI-запросы</th><th>Токены</th><th>Стоимость</th></tr></thead><tbody>{data.users.map((row, index) => <tr key={row.user?.id ?? `deleted-${index}`}><td><UserLink user={row.user} area="usage" /></td><td>{row.user && <RoleBadge role={row.user.role} />}</td><td>{formatMetric(row.totals.requestCount)}</td><td>{formatMetric(row.totals.totalTokens)}{row.totals.unknownTokenCount > 0 && <small> {row.totals.unknownTokenCount} без usage</small>}</td><td>{formatCost(row.totals.knownCostUsd)}{row.totals.unknownCostCount > 0 && <small> {row.totals.unknownCostCount} без стоимости</small>}</td></tr>)}</tbody></table></div><AnalyticsPagination page={data.page} totalPages={data.totalPages} onChange={setUsersPage} /></> : <AnalyticsState kind="empty">Пользователей с AI-вызовами нет.</AnalyticsState>}</ViewState></section>}
			{!blocked && <section className="profile-analytics__section"><h3>История AI-запросов</h3><ViewState state={events} retry={() => setReload((n) => n + 1)}>{(data) => data.events.length ? <><div className="profile-analytics__table-wrap"><table className="profile-analytics__table"><thead><tr><th>Дата</th>{!userId && <th>Пользователь</th>}<th>Модель</th><th>Тип</th><th>Токены</th><th>Стоимость</th><th>Статус</th></tr></thead><tbody>{data.events.map((event) => <tr key={event.id}><td>{formatLocalDate(event.createdAt)}</td>{!userId && <td><UserLink user={event.user} area="usage" /></td>}<td>{event.model}<small>{event.provider}</small></td><td>{purposeLabel(event.purpose)}</td><td>{formatMetric(event.totalTokens)}</td><td>{formatCost(event.estimatedCostUsd)}</td><td><AnalyticsStatus status={event.status} /></td></tr>)}</tbody></table></div><AnalyticsPagination page={data.page} totalPages={data.totalPages} onChange={setEventsPage} /></> : <AnalyticsState kind="empty">AI-запросы не найдены.</AnalyticsState>}</ViewState></section>}
		</div>
	</AdminShell>;
}

function ActivityView({ userId }: { userId?: string }) {
	const [period, setPeriod] = useState<ProfilePeriod>('30d');
	const [eventType, setEventType] = useState('');
	const [page, setPage] = useState(1);
	const [reload, setReload] = useState(0);
	const filters = { period, userId, eventType, page, pageSize: PAGE_SIZE };
	const result = useAdminRead<AdminActivityEvents>(JSON.stringify(filters), () => getAdminActivity(filters), reload);
	return <AdminShell section="activity" title="Активность" description={userId ? 'Действия выбранного пользователя' : 'Общий журнал действий'}><div className="profile-analytics admin-analytics">
		{userId && <p><Link to="/admin/activity">Общая активность</Link>{' · '}<Link to={`/admin/users/${encodeURIComponent(userId)}/usage`}>Использование AI пользователя</Link></p>}
		<div className="profile-analytics__filters"><CustomSelect value={period} options={PROFILE_PERIOD_OPTIONS} onChange={(value) => { setPage(1); setPeriod(value as ProfilePeriod); }} ariaLabel="Период активности" />
			<CustomSelect value={eventType} options={[{ value: '', label: 'Все действия' }, ...ACTIVITY_EVENT_OPTIONS]} onChange={(value) => { setPage(1); setEventType(value); }} ariaLabel="Фильтр по типу действия" /></div>
		<ViewState state={result} retry={() => setReload((n) => n + 1)}>{(data) => data.events.length ? <><div className="profile-analytics__activity-list">{data.events.map((event) => <article key={event.id} className="profile-analytics__activity-item"><div>{!userId && <UserLink user={event.user} area="activity" />}<strong>{activityEventLabel(event.eventType)}</strong><span>{formatLocalDate(event.createdAt)}</span></div><div><span>{activityResourceLabel(event.resourceType)}</span><AnalyticsStatus status={event.status} /></div></article>)}</div><AnalyticsPagination page={data.page} totalPages={data.totalPages} onChange={setPage} /></> : <AnalyticsState kind="empty">За выбранный период событий нет.</AnalyticsState>}</ViewState>
	</div></AdminShell>;
}

export function AdminUsagePage() { const { userId } = useParams(); return <UsageView key={userId ?? 'all'} userId={userId} />; }
export function AdminActivityPage() { const { userId } = useParams(); return <ActivityView key={userId ?? 'all'} userId={userId} />; }
