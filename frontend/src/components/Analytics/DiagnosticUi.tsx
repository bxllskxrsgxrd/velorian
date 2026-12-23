import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { ApiError } from '../../api/httpClient';
import type { DiagnosticRead } from '../../hooks/useAdminDiagnosticRead';
import type { DiagnosticEvent } from '../../types/observability';
import { diagnosticLabel, durationLabel, RUN_LABELS } from '../../utils/diagnosticLabels';
import { formatLocalDate, formatMetric } from '../../utils/profileAnalytics';
import { Button } from '../ui/Button/Button';
import { AnalyticsState, AnalyticsStatus } from './AnalyticsUi';

export function DiagnosticState<T>({ state, retry, children }: { state: DiagnosticRead<T>; retry: () => void; children: (value: T) => ReactNode }) {
	if (!state) return <AnalyticsState kind="loading">Загрузка диагностики…</AnalyticsState>;
	if (state.error) {
		const status = state.error instanceof ApiError ? state.error.status : null;
		const text = status === 403 ? 'Нет доступа к диагностике.' : status === 404 ? 'Генерация не найдена.' : status === 409
			? 'История изменилась. Обновите её с первой страницы.' : status === 422 ? 'Проверьте значения фильтров.' : 'Не удалось загрузить диагностику.';
		return <AnalyticsState kind="error" onRetry={status === 403 || status === 404 ? undefined : retry}>{text}</AnalyticsState>;
	}
	return state.value ? children(state.value) : <AnalyticsState kind="empty">Данных нет.</AnalyticsState>;
}

export function RunStatusBadge({ status }: { status: string }) {
	return <span className={`analytics-ui__status${status === 'failed' ? ' analytics-ui__status--error' : status === 'completed' ? ' analytics-ui__status--success' : ''}`}>{RUN_LABELS[status] ?? status}</span>;
}

export function CursorPagination({ index, hasMore, onPrevious, onNext }: { index: number; hasMore: boolean; onPrevious: () => void; onNext: () => void }) {
	return <div className="analytics-ui__pagination" aria-label="Пагинация">
		<Button variant="outline" disabled={!index} onClick={onPrevious}>Назад</Button>
		<span>Страница {index + 1}</span>
		<Button variant="outline" disabled={!hasMore} onClick={onNext}>Вперёд</Button>
	</div>;
}

// Explicit display vocabulary: never render arbitrary metadata, raw payloads or exceptions.
const NUMERIC_FIELDS: Record<string, string> = {
	ttft_ms: 'TTFT попытки', admission_ms: 'Допуск, мс', provider_elapsed_ms: 'Время провайдера, мс', call_elapsed_ms: 'AI-вызов, мс', run_elapsed_ms: 'Генерация, мс',
	input_tokens: 'Входные токены провайдера', output_tokens: 'Выходные токены провайдера', total_tokens: 'Всего токенов провайдера', cached_tokens: 'Cached токены провайдера', latency_ms: 'Latency события, мс',
	estimated_input_tokens: 'Оценка входных токенов', estimated_system_tokens: 'Оценка системных токенов', estimated_history_tokens: 'Оценка токенов истории',
	estimated_memory_tokens: 'Оценка токенов Memory', estimated_document_tokens: 'Оценка токенов документов', estimated_knowledge_tokens: 'Оценка токенов знаний',
	estimated_summary_tokens: 'Оценка токенов сводки', estimated_user_tokens: 'Оценка пользовательских токенов',
	system_tokens: 'Оценка системных токенов', history_tokens: 'Оценка токенов истории', memory_tokens: 'Оценка токенов Memory',
	summary_tokens: 'Оценка токенов сводки', document_tokens: 'Оценка токенов документов', user_tokens: 'Оценка пользовательских токенов',
	selected_count: 'Выбрано', candidate_count: 'Кандидатов', excluded_count: 'Исключено', filtered_count: 'Отфильтровано', applied_count: 'Применено',
	stale_count: 'Устаревших изменений', unknown_write_count: 'Записей с неизвестным результатом', queue_depth: 'Глубина очереди', retry_index: 'Номер retry',
	context_budget: 'Бюджет контекста', max_input_budget: 'Входной бюджет', effective_history_budget: 'Бюджет истории',
	context_attached_count: 'Вложений в контексте', message_count: 'Сообщений в контексте', partial_chars: 'Сохранено символов',
	cost_units: 'Стоимость, 10⁻⁸ USD', actual_units: 'Фактическая стоимость, 10⁻⁸ USD',
};
const ENUM_FIELDS: Record<string, string> = { attempt: 'Контекст попытки', reason: 'Причина', result: 'Результат', dispatch_state: 'Отправка провайдеру',
	finish_reason: 'Причина завершения', error_stage: 'Этап ошибки', usage_state: 'Полнота usage', cost_state: 'Полнота стоимости', commit_ack: 'Подтверждение записи',
	provider: 'Провайдер', model: 'Модель', purpose: 'Назначение', previous_status: 'Предыдущий статус' };

export function DiagnosticEventContent({ event }: { event: DiagnosticEvent }) {
	return <>
		<div className="observability__event-heading"><strong>{diagnosticLabel(event.event_type)}</strong>{event.status && <AnalyticsStatus status={event.status} />}</div>
		<div className="observability__event-meta"><time dateTime={event.created_at}>{formatLocalDate(event.created_at)}</time><code>{event.event_type}</code></div>
		{event.error_code && <p className="observability__error-code">Код ошибки: <code>{event.error_code}</code></p>}
		{event.usage_event_id && <p className="observability__attempt">AI-попытка: <code>{event.usage_event_id}</code></p>}
		<dl className="observability__measurements">
			{event.duration_ms !== null && <div><dt>Продолжительность события</dt><dd>{durationLabel(event.duration_ms)}</dd></div>}
			{Object.entries(NUMERIC_FIELDS).map(([key, label]) => typeof event.metadata[key] === 'number' && <div key={key}><dt>{event.event_type === 'AI_FINAL_CONTEXT' && key === 'input_tokens' ? 'Оценка входных токенов' : label}</dt><dd>{formatMetric(event.metadata[key] as number)}{key === 'ttft_ms' ? ' мс' : ''}</dd></div>)}
			{Object.entries(ENUM_FIELDS).map(([key, label]) => typeof event.metadata[key] === 'string' && <div key={key}><dt>{label}</dt><dd>{event.metadata[key] as string}</dd></div>)}
		</dl>
	</>;
}

export function DiagnosticEventLinks({ event }: { event: DiagnosticEvent }) {
	return <details className="observability__links"><summary>Идентификаторы и связи</summary><dl className="observability__measurements">
		<div><dt>Событие</dt><dd><code>{event.event_id}</code></dd></div>
		{event.user_id && <div><dt>Пользователь</dt><dd>{event.user_id}</dd></div>}
		{event.generation_run_id && <div><dt>Генерация</dt><dd><Link to={`/admin/generations/${encodeURIComponent(event.generation_run_id)}`}>{event.generation_run_id}</Link></dd></div>}
		{event.request_id && <div><dt>Запрос</dt><dd>{event.request_id}</dd></div>}
		{event.instance_id && <div><dt>Экземпляр</dt><dd>{event.instance_id}</dd></div>}
		{event.sequence !== null && <div><dt>Локальный sequence</dt><dd>{event.sequence} (не глобальный порядок)</dd></div>}
	</dl></details>;
}
