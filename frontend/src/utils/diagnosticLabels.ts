export const DIAGNOSTIC_LABELS: Record<string, string> = {
	'security.diagnostics_export_prepared': 'Диагностика подготовлена к экспорту',
	CONTEXT_BUILD_STARTED: 'Сборка контекста начата', CONTEXT_BUILD_FINISHED: 'Сборка контекста завершена',
	CONTEXT_PROTECTED_FACTS: 'Защищённые факты контекста', CONTEXT_COMPACT_RETRY: 'Повтор с компактным контекстом',
	AI_FINAL_CONTEXT: 'Контекст подготовлен', AI_CALL_STARTED: 'AI-вызов начат', AI_FIRST_CONTENT: 'Первый контент AI',
	AI_ADMISSION_DECISION: 'Допуск AI-вызова', AI_PROVIDER_INTERACTION_CONFIRMED: 'Взаимодействие с провайдером подтверждено',
	AI_PROVIDER_ATTEMPT_FINISHED: 'AI-попытка завершена', AI_USAGE_RECORDED: 'Usage зарегистрирован', AI_USAGE: 'Квитанция usage',
	AI_BUDGET_FINALIZATION: 'Завершение расчёта бюджета', GENERATION_STATE_CHANGED: 'Изменение состояния генерации',
	GENERATION_ADMISSION: 'Допуск генерации', GENERATION_STARTED: 'Генерация начата', GENERATION_COMPLETED: 'Генерация завершена',
	GENERATION_FAILED: 'Ошибка генерации', GENERATION_STOPPED: 'Генерация остановлена',
	GENERATION_INTERRUPTED: 'Генерация прервана', GENERATION_SUBSCRIPTION_OPENED: 'Подключение к генерации',
	GENERATION_SUBSCRIPTION_CLOSED: 'Подключение закрыто', GENERATION_SNAPSHOT_SENT: 'Снимок генерации отправлен', GENERATION_RECONNECT_FAILED: 'Ошибка переподключения',
	MEMORY_RETRIEVAL_STARTED: 'Поиск Memory начат', MEMORY_RETRIEVAL_FINISHED: 'Поиск Memory завершён', MEMORY_JOB_QUEUED: 'Фоновая задача Memory поставлена в очередь',
	MEMORY_JOB_SKIPPED: 'Фоновая задача Memory пропущена', MEMORY_JOB_FAILED: 'Ошибка фоновой задачи Memory', MEMORY_JOB_CANCELLED: 'Фоновая задача Memory отменена',
	MEMORY_EXTRACTION_STARTED: 'Извлечение Memory начато', MEMORY_EXTRACTION_FINISHED: 'Извлечение Memory завершено', MEMORY_EXTRACTION_SKIPPED: 'Извлечение Memory пропущено',
	MEMORY_PATCH_VALIDATED: 'Изменения Memory проверены', MEMORY_PATCH_SAVED: 'Изменения Memory сохранены',
	RAG_RETRIEVAL_STARTED: 'Поиск RAG начат', RAG_RETRIEVAL_FINISHED: 'Поиск RAG завершён', KNOWLEDGE_RETRIEVAL: 'Поиск знаний', KNOWLEDGE_RETRIEVAL_EMPTY: 'Знания не найдены',
	'security.authentication': 'Проверка учётных данных', 'security.account_created': 'Аккаунт создан', 'security.session_ended': 'Завершение сессии',
	'security.access_denied': 'Отказ в доступе', 'security.csrf_rejected': 'CSRF-проверка отклонена', 'security.owner_assigned': 'Владелец назначен',
	'security.account_purged': 'Аккаунт удалён оператором', 'admin.role_changed': 'Роль изменена',
};
export const RUN_LABELS: Record<string, string> = { queued: 'В очереди', running: 'Выполняется', completed: 'Завершена', failed: 'Ошибка', stopped: 'Остановлена', interrupted: 'Прервана' };
export const COMPLETENESS_REASONS: Record<string, string> = {
	best_effort: 'Источники best effort: полнота не гарантируется', run_active: 'Генерация ещё выполняется', origin_unknown: 'Исходный контекст неизвестен',
	ambiguous_root: 'Неоднозначный корень операции', source_unavailable: 'Один из источников недоступен или отсутствует', read_limit: 'Достигнут лимит чтения',
	invalid_records: 'Некорректные записи пропущены', legacy_records: 'Старые записи без v1 не включены', missing_parent: 'Причинный предок вне доступного окна',
	event_conflict: 'Обнаружены противоречивые записи', parent_cycle: 'Цикл причинных связей; порядок ограничен',
};
export function diagnosticLabel(kind: string) { return DIAGNOSTIC_LABELS[kind] ?? 'Диагностическое событие'; }
export function durationLabel(value: number | null) { return value === null ? 'Нет данных' : `${new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 }).format(value)} мс`; }
