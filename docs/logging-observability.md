# Logging & Observability — LOG.0–LOG.7

## Статус и границы

LOG.7 завершён с вердиктом **GO для объединения с main**. Полный протокол:
[logging-final-acceptance.md](logging-final-acceptance.md). Это не допуск реальных пользователей;
реальное развёртывание остаётся отдельным направлением Production Readiness.
Исторические разделы ниже сохраняют фактические границы прежних этапов; контракт Timeline
описан в LOG.4, readers/UI — в LOG.5.1, экспорт и разрешённое исключение для миграции — в LOG.5.2.

LOG.0 — диагностика и согласованное направление развития; LOG.1 — контракт и privacy-граница.
LOG.1.1 добавляет передачу серверного диагностического контекста; исходная ревизия этапа
`9a35cbb16190814216c3dda3fdda1cecd66daef2`, та же ветка `feat/logging-observability`.
Исходная ревизия LOG.1: `47b0ca8e3412a75c751d572193c6c49f09b18b38`, ветка `feat/logging-observability`.
Это основа последующей инструментализации, а не реализация Generation Timeline или полного Security Audit.

Сохранён модульный монолит FastAPI, один существующий `velorian.observability`, JSONL,
Prometheus и SQL-хранилища. Новых зависимостей, таблиц, миграций, очередей, API и UI нет.
В LOG.1/LOG.1.1 синхронный RotatingFileHandler и deferred SQL writes ещё не заменялись.
Их замена и отдельная защита операционного AI Usage описаны в разделе LOG.1.2 ниже.
Бизнес-операции, NDJSON, бюджетные ключи, платные попытки, X-Request-ID и идемпотентность не меняются.

## Решения LOG.0 для следующих этапов

| Источник | Назначение и ограничения |
| --- | --- |
| ActivityEvent | User Activity; позднее безопасные вехи Agent Activity. Текущие записи best effort, обычно после основной транзакции |
| RoleChangeAudit | Канонический аудит смены ролей, уже в одной транзакции с изменением роли |
| Будущий Security Audit | Отдельный долговечный аудит критических действий; не копировать целиком RoleChangeAudit |
| AIUsageEvent | Факты использования AI, статусы, nullable tokens/cost; неизвестная стоимость остаётся null |
| GenerationRun | Операционное состояние генерации, не полная история этапов |
| MemoryExtractionRun | Операционная защита от повторной extraction; нельзя удалять как обычную телеметрию |
| AIBudgetDay / AIBudgetReservation | Финансовый admission/settlement ledger; не очищать по сроку хранения логов |
| JSONL / Prometheus | Техническая диагностика / агрегированные метрики без ID в labels |

Будущие SQL-readers должны возвращать безопасные проекции. Существующий helper, читающий целиком
JSONL и архивы по correlation_id, не предназначен для интерактивного административного timeline.
Не открывать raw-файлы через HTTP и не обходить авторизацию при отказе БД.

Для Alpha остаётся направление PostgreSQL + единый технический JSONL; отдельный proxy-журнал
принадлежит Nginx. Kafka, новый глобальный state manager и отдельная инфраструктура tracing не требуются.
В будущем нужны bounded writers вне event loop, учёт потерь, ограниченный shutdown drain,
периодическая cleanup небольшими порциями и ротация с одним владельцем.
Сначала вводить bounded writer, затем увеличивать число событий, не логировать streaming delta.

Предварительная политика хранения LOG.0: User 90 дней, Agent 30, Security 180, безопасные сводки ошибок 30,
AI Usage 365, единый JSONL 30; DEBUG в production выключен. Это проектные значения, **не реализованная
retention-политика**. Квоты, time/size rotation, сжатие закрытых архивов и реальные host-права требуют
отдельного этапа. Оценки объёма LOG.0 не являются измерением ёмкости реального сервера.

## Реализация и каталог

Код контракта: `backend/app/core/event_contracts.py`.
Единственный registry: `backend/app/core/event_catalog.py` (`EVENT_REGISTRY`, immutable mapping).
В LOG.1 зарегистрировано **67** типов. Тестовые события в production registry не включены.
Каждый EventSpec содержит стабильное имя, schema_version, категорию, разрешённые уровни/статусы,
индивидуальную metadata-схему, error_codes, исполнителя по умолчанию, класс гарантии и назначение.
FieldRule определяет тип, enum/trusted vocabulary, обязательность и числовой предел.

Категории: `user`, `agent`, `security`, `system`. Исполнители: `user`, `agent`, `system`, `operator`, `anonymous`.
Тип исполнителя не предоставляет права доступа. Его идентификатор не выводится автоматически из user_id.

Каталог сохраняет имена APPLICATION_*, HTTP_REQUEST, AI_USAGE, AI_* / GROQ_*, GENERATION_*,
BRANCH_SUMMARY_METRICS, MEMORY_JOB_*, STORAGE_COMPENSATION_* и RUNTIME_LOG.
Также описаны существующие auth.*, conversation.*, knowledge.*, file.*, project.* и admin.role_changed.
Регистрация user/security типов сама по себе не меняет существующие DB-записи и их сериализацию.
AI_BUDGET_RESERVATION_EXCEEDED сохраняет прежнюю техническую проекцию без reservation_key и денежных
полей, которые не выводились прежней allowlist; это не замена ledger.

## Контракт v1 и версионирование

Публичная граница: `build_event`, `parse_event`, `serialize_event`.
Перед сериализацией выполняется повторная проверка, включая изменения mutable metadata после создания
модели. Прямые Pydantic dump/construct/copy не являются границей записи; использовать serialize_event.
Контракт не выполняет IO. Форматтер существующего логгера принимает валидный v1 без второй системы записи.

| Поля | Семантика |
| --- | --- |
| event_id, event_type, schema_version | UUID события, стабильный тип, явная версия 1 |
| category, level, status | Категория из registry, разрешённый uppercase уровень, nullable статус |
| actor_type, actor_user_id | Кто совершил действие; actor_user_id может отсутствовать |
| user_id | Владелец данных/учётный пользователь в новом событии; не переопределяет историческое значение |
| subject_user_id | Пользователь, над которым выполняется административное действие |
| correlation_id, request_id | Логическая операция / конкретная HTTP-доставка |
| generation_run_id, conversation_id, project_id, usage_event_id | Nullable связи с существующими сущностями |
| parent_event_id, sequence | Причинная связь / локальная последовательность этапов |
| created_at, recorded_at | UTC-время возникновения / время фиксации, если оно действительно известно |
| duration_ms, error_code | Неотрицательная конечная длительность / код из схемы события |
| app_version, instance_id | Проверенная серверная версия / UUID экземпляра процесса |
| metadata | Только индивидуально разрешённые ограниченные значения |

build_event генерирует UUIDv4 event_id и UTC created_at на сервере; по умолчанию instance_id — UUID процесса.
Версию, категорию и event_id нельзя передать в builder извне. Обязательны тип и уровень; actor_type берётся
из каталога, остальные связи опциональны. parse_event требует идентичность, версию, категорию, уровень,
исполнителя, время возникновения и metadata; не создаёт недостающие исторические значения.
Времена с часовым поясом нормализуются в UTC, naive timestamp отклоняется.

recorded_at по умолчанию **null**: подготовка JSON не означает сохранение. Его заполнение у реальной
границы записи — задача будущего writer. Не выдавать timestamp адаптера за момент durable commit.
app_version также null до явной передачи значения из доверенного server vocabulary; не читать для этого .env.
Не создаются UUID отсутствующих проектов, диалогов или попыток. Для v1 связи — канонические ненулевые UUID.

Изменение обязательности, смысла или несовместимое изменение типа требует новой версии с явным reader.
Неизвестные версии отклоняются. Не делать фиктивный backfill таймингов, токенов, TTFT и causal links.

## Корреляция и совместимость v0

correlation_id v1 — серверный ID логической операции; request_id — ID одного HTTP-запроса.
Новая reconnect-доставка в будущем получает свой request_id и сохраняет корень операции.
generation_run_id идентифицирует генерацию, usage_event_id — конкретную AI usage запись,
parent_event_id — причинного предшественника, sequence — только локальный порядок.
Нельзя объединять операции разных пользователей по входному клиентскому заголовку.
Передача этих связей через middleware, worker и MemoryJob реализована в LOG.1.1; lifecycle и ограничения
долговременного восстановления описаны ниже.

Существующий `log_technical_event(level, event, **fields)` продолжает выдавать плоскую историческую
проекцию **v0** (`event`, `timestamp`, `run_id`, остальные прежние поля). Она проверяется тем же registry,
но не переименовывается в v1 и не получает выдуманные связи. Начиная с LOG.1.1 при наличии серверного
контекста к ней добавляется вложенный envelope `diagnostic` v1 с собственным event_id и подтверждёнными
связями. Одна строка — одно событие с совместимой legacy-проекцией, один logger и прежние handlers.
Старый timestamp не объявляется recorded_at. Отсутствие значения остаётся отсутствием.
Никакие старые поля в PostgreSQL, profile/admin projections или роли не переинтерпретируются.
В частности, user_id старой ActivityEvent admin.role_changed обозначает актёра; это не новый owner/subject.

Для старого correlation_id сохранён diagnostic_id: UUID остаётся UUID, произвольный клиентский ID
детерминированно псевдонимизируется только в диагностике. Этот псевдоним не является новым operation ID v1.
X-Request-ID в ответе, исходные API/GenerationRun/usage IDs, бюджетные ключи и дедупликация не меняются.
Неканонические entity IDs в диагностике не создаются; тестовая legacy vocabulary задаётся только фикстурой.

Сохранены счётчик velorian_technical_events_total, имена/уровни зарегистрированных событий,
safe driver codes, provider attempt/usage links, статусы и null usage. До Prometheus допускаются только
зарегистрированные event/level пары, без ID/metadata labels. Отказ счётчика не подавляет JSONL-событие.
Проверяемые enum finish_reason_raw и prompt_block_reason_raw теперь допустимы и в production; произвольные
provider strings не проходят. Это сохраняет полезные причины завершения без provider response text.
Подробная development-диагностика Groq остаётся за существующим development + debug gate и не становится
metadata v1. Production formatter по-прежнему не выводит текстовые сообщения библиотек и traceback.

## Политика разрешённых данных и ошибок

Вместо общего списка ключей используется EventSpec конкретного события. Строгий v1 целиком отклоняется
при неизвестном типе/поле, неверном уровне, статусе, типе или значении. EventValidationError содержит только
фиксированный код, без исходного payload/exception repr. На путях валидации нет повторного логирования.
В существующей best-effort проекции v0 недопустимые поля отбрасываются по одному, чтобы сохранить валидную
диагностику. Неизвестное событие/уровень полностью отбрасываются. Потери пока не учитываются отдельным
новым счётчиком — это часть bounded delivery следующего этапа.

Разрешены UUID, конечные неотрицательные числа в индивидуальных пределах, проверенные enum и технические
значения из EventPolicy. Имена моделей — только значения серверной конфигурации, endpoints — только
зарегистрированные шаблоны маршрутов или unmatched, prompt_versions — явный серверный список.
Новый код версии prompt надо добавить в список. Дополнительно проверяются форма и длина технических строк.
EventPolicy нельзя наполнять из request, provider body, произвольного kwargs или пользовательских настроек.
Имена исключений, DB-коды, provider error codes перечислены отдельно; неизвестные значения не допускаются.
Для нового безопасного кода требуется регистрация, а не расширение до произвольной строки.

Запрещены пароли, ключи, cookies, auth/CSRF tokens, .env, DSN, тексты сообщений/ответов/документов/Memory,
system prompts, скрытые рассуждения, сырые исключения/заголовки, URL с query и SQL.
Нет default=str, произвольных объектов, ORM-конверсии или regex-маскирования как единственного барьера.
Control/format/surrogate characters и разделители строк Unicode запрещены в строковых значениях.
Обычный Unicode допустим в явно зарегистрированном enum, но не превращается в поле свободного текста.

Production formatter проверяет v1 и v0 повторно. Нераспознанные/повреждённые записи становятся безопасным
RUNTIME_LOG без исходного сообщения; logger и exception_type тоже ограничены vocabulary.
Отказ IO, metrics или диагностического handler не заменяет результат основной операции.

## Лимиты

| Объект | Лимит LOG.1 |
| --- | --- |
| metadata | 4096 байт итогового JSON UTF-8, не более 64 полей |
| Полное событие | 8192 байта итогового JSON UTF-8 |
| Вложенность | Envelope → metadata → scalar: metadata плоская, вложенные dict/list/tuple/set запрещены |
| Коллекции | Только envelope и ограниченная metadata map; коллекции значений не разрешены |
| Строки | Enum до 1024 символов; ID 36; error/status 80; model/prompt/app version 160; endpoint 256 |
| Числа | bool не считается int; токены/счётчики/sequence до 10^12, длительность до 31 536 000 000 ms |

NaN, Infinity, отрицательные значения и неправильные типы отклоняются. Размер измеряется после escape
и кодирования в UTF-8. Усечения JSON и повреждения строки нет: событие отклоняется или formatter выдаёт
маленькую безопасную заглушку. Formatter также ограничивает размер входной строки перед JSON parsing.

## Гарантии и последствия

| Класс | Контракт и дальнейшая реализация |
| --- | --- |
| critical_audit | Для access/admin/settings/export. RoleChangeAudit остаётся каноническим. Будущие транзакционные изменения PostgreSQL и их аудит фиксировать атомарно; JSONL не доказывает durable audit |
| operational | AI_USAGE описывает проекцию существующего AIUsageEvent. Ledger, GenerationRun, MemoryExtractionRun сохраняют собственные источники истины и гарантии |
| best_effort | User/Agent activity и технические события; отказ диагностики не ломает основную операцию; будущая bounded доставка должна учитывать потери |

LOG.1 задаёт эти классы, но не добавляет транзакционную запись critical_audit, новые physical writers
или batch. Регистрация admin.role_changed не делает вторую копию SQL-аудита.
Будущая аварийная остановка AI должна оставаться возможной при отказе БД; защищённый operator audit и
reconciliation проектируются отдельно. Успешная запись намерения export не доказывает получение файла.

## Пример безопасного v1

```python
from app.core.event_contracts import build_event, serialize_event

event = build_event(
    "AI_PROVIDER_ATTEMPT_FINISHED",
    level="INFO",
    status="success",
    # Связи добавляются лишь когда существуют реальные серверные UUID.
    metadata={"provider": "gemini", "attempt": "full", "finish_reason": "stop", "output_tokens": None},
)
wire_json = serialize_event(event)
```

Результат содержит server UUID event_id, schema_version=1, category=agent, actor_type=agent,
UTC created_at, instance_id процесса. recorded_at, app_version и отсутствующие связи остаются null.
metadata содержит только четыре указанных безопасных поля; неизвестные токены не заменены нулём.
Для обычного lifecycle события допустим прежний `log_technical_event("info", "APPLICATION_READY")`.
Он остаётся v0 и проходит тот же каталог, существующий formatter и handler.

## Правила добавления события

1. Выбрать существующий тип или зарегистрировать стабильный новый EventSpec с версией, категорией,
   уровнями, статусами, исполнителем, гарантией и назначением. Не переименовывать публичные типы без причины.
2. Описать индивидуальные FieldRule, required значения, enum и error codes. Для технической строки
   нужен проверенный server vocabulary, а не только regex/длина; свободного text/JSON поля нет.
3. Различать owner, actor и subject, не присваивать ID неизвестных сущностей. Не протаскивать клиентский
   X-Request-ID в v1 как корень серверной операции.
4. Добавить позитивную сериализацию и негативные privacy/size/type тесты с синтетическими данными.
5. Для нового persistence отдельно реализовать гарантию. Не считать регистрацию событием аудита,
   не выводить внутренние поля через profile/admin API автоматически и не добавлять streaming delta.

## Границы следующих этапов

| Этап | Задача |
| --- | --- |
| LOG.1.1 | Реализована передача server operation/request/run/usage/parent связей через HTTP, worker, MemoryJob; без изменения idempotency/budget semantics |
| LOG.2.1 | Nullable серверные диагностические связи в SQL для долговременного восстановления, без переопределения исторических correlation_id |
| LOG.2 | User Activity и полный Security Audit, необходимые миграции и атомарность критических изменений |
| LOG.3 | Agent milestones для context/files/RAG/Memory, bounded instrumentation, без содержимого и лишних AI-вызовов |
| LOG.4 | Generation Timeline: причинные связи, provider/request TTFT, commit/handoff/terminal; не путать HTTP 200 и успешный stream, publication и receipt |
| LOG.5 | RBAC, безопасные SQL-readers/UI и ограниченный owner export с аудитом; никаких raw-файлов |
| LOG.6 | Retention/cleanup/quotas/расширенная rotation; bounded writers/batching и учёт потерь выполнены раньше, в LOG.1.2 |
| LOG.7 | Комплексная приёмка, privacy/failure/performance проверки на изолированном стенде |

За пределами выполненного LOG.1.1 остаются последующие этапы, полные backend/PostgreSQL/S3/frontend/Docker/
browser/load проверки и проверка реальной инфраструктуры. Успех LOG не является разрешением на deployment
или допуск Alpha.

## Проверки LOG.1

Используются синтетические данные, изолированный SQLite/временные файлы из существующего conftest,
PYTHON_DOTENV_DISABLED=1, mock provider transports; реальные AI, рабочая БД, backend/data, пользовательские
файлы, .env и журналы не используются.

Первый тест наличия builder был красным до реализации. Промежуточный профильный прогон: 111 passed.
Финальный профильный запуск после сверки safe provider error codes: **232 passed in 6.76s**, exit 0,
без предупреждений. Отдельные регрессии предварительно подтвердили отбрасывание четырёх существующих
AI-кодов неполным каталогом; каталог дополнен, проверки проходят в этом итоговом запуске.

```bash
cd backend
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q \
  tests/test_event_contracts.py tests/test_observability.py tests/test_runtime_health.py \
  tests/test_generation_diagnostics.py tests/test_groq_diagnostics.py \
  tests/test_generation_persistence.py tests/test_memory_tasks.py tests/test_storage_consistency.py \
  tests/test_api.py::test_retries_rejected_history_with_compact_context \
  tests/test_api.py::test_branch_summary_contains_only_evicted_active_history \
  tests/test_api.py::test_branch_summary_metrics_follow_server_flags_and_log_completion_details \
  tests/test_api.py::test_branch_summary_growth_warning_does_not_reject_completed_summary \
  tests/test_api.py::test_branch_summary_rejects_length_finish_reason_but_keeps_metrics \
  tests/test_api.py::test_chat_context_builder_logs_context_token_breakdown
```

Это адресный набор, **не полный backend suite**. Дополнительные persistence/Memory/storage/summary/context
сценарии включены из-за ужесточения схем соответствующих диагностических событий.
Существующие assertions сохранены. Синтетическая vocabulary и TEST_TECHNICAL_EVENT регистрируются
только явной тестовой фикстурой, не разрешены в production. `git diff --check` выполнен без ошибок.
Файл backend/Dockerfile copy на исходной проверке отсутствовал; действий с ним не выполнялось.

Применены skill-router, Software Architecture, TDD и Verification Before Completion.

## LOG.5.1 — административные интерфейсы

Исходная ревизия `aaaa2598c523fb9991a18c076a8415995ba4e06a`, ветка `feat/logging-observability`.
Переиспользованы AdminShell, AnalyticsUi, CustomSelect, Button, существующие SCSS и темы Velorian.
Новые страницы загружаются через существующий React lazy/Suspense. Остальная админка не переработана.
Схема, индексы, writers, бизнес-логика AI/GenerationRun/Memory и финансовый ledger не изменены.
Экспорт LOG.5.2, retention/ротация/очистка и новые сервисы не реализованы.

### Страницы и источники

| Страница | Источник и назначение |
| --- | --- |
| `/admin/activity` | Прежний общий журнал действий пользователей и прежний API; сохранены scoped user-страницы |
| `/admin/agent-activity` | Ограниченное окно валидированных v1 agent-событий JSONL: Context Builder, Memory, RAG, AI/lifecycle |
| `/admin/generations` | Серверный список GenerationRun, безопасная идентичность пользователя и прямые канонические usage-квитанции |
| `/admin/generations/:runId` | Прежний Timeline API LOG.4, без изменения его контракта; отдельная текущая SQL-сводка квитанций выбранного run |
| `/admin/security` | Канонические SecurityAuditEvent и RoleChangeAudit; без повторной Activity-проекции смены роли |

Прежние `/admin`, `/admin/users`, `/admin/usage`, `/admin/users/:userId/{usage,activity}`,
`/profile/activity`, `/profile/usage` и `/profile/security` сохранены.

### Добавочные read-only API

Все три маршрута используют `require_admin`, синхронные worker handlers и `Cache-Control: no-store` /
`Pragma: no-cache`. Ни один из них не принимает путь к файлу. Изменяемых методов нет.

| GET | Поддерживаемые параметры | Результат |
| --- | --- | --- |
| `/api/admin/generation-runs` | `period`, `userId`, `runId`, `provider`, `model`, `status`, `page`, `pageSize` | `runs`, `page`, `pageSize`, `total`, `totalPages` |
| `/api/admin/agent-activity` | `period`, `userId`, `eventType`, `status`, `pageSize`, `cursor` | `events` (канонические v1), `source`, `completeness`, `conflicts`, `snapshot_at`, `next_cursor`, `has_more` |
| `/api/admin/security` | `period`, `actorUserId`, `subjectUserId`, `eventType`, `status`, `page`, `pageSize` | `events`, `page`, `pageSize`, `total`, `totalPages` |

`period=7d|30d|90d|all`, по умолчанию 30d; `pageSize=1..100`, по умолчанию 20.
SQL `page=1..100000`; UUID проверяются backend. Строковые фильтры ограничены длиной и используют
точное SQL-сравнение с bound parameters. Неподдерживаемые статусы/типы возвращают 422, безопасный код
для неизвестного типа — `OBSERVABILITY_FILTER_INVALID`. UI предлагает только поддерживаемые фильтры.

GenerationRun сортируется сервером по `(created_at DESC, id DESC)`. Страница требует COUNT,
ограниченный SELECT запуска, один bounded lookup `{id,login}` и одну GROUP BY выборку AIUsageEvent
по ID страницы. Нет чтения сообщений, N+1, загрузки всех квитанций в Python или JSONL-сканирования
для списка генераций. Пустая страница не запрашивает users/usage.

Поля запуска: `id`, `user`, `createdAt`, `startedAt`, `finishedAt`, `provider`, `model`, `status`,
`durationMs`, `errorCode`, `usage`. Модель/провайдер проходят текущую policy, errorCode — allowlist.
`usage` содержит `requestCount`, nullable `inputTokens/outputTokens/cachedTokens/totalTokens/knownCostUsd`,
`unknownCostCount`, `unknownTokenCount`. Суммы — только AIUsageEvent с одновременно совпадающими
`generation_run_id` и `user_id`. Legacy correlation/root не превращается в прямую финансовую связь.
`knownCostUsd` — известная часть прежней ориентировочной стоимости из квитанций, не счёт провайдера.
Unknown tokens/cost не заменяются нулём; `requestCount=0` означает лишь отсутствие таких квитанций.
`unknownTokenCount` сохраняет прежнюю семантику аналитики: число квитанций без total_tokens.

GenerationRun не хранит durable monotonic duration, поэтому `durationMs` списка пока NULL даже
при наличии UTC started/finished. Интерфейс не восстанавливает измерение из wall clock и не выдаёт
сумму latency AI-вызовов за длительность run. Timeline показывает измеренные длительности событий,
TTFT отдельных попыток и `run_elapsed_ms` из GENERATION_STATE_CHANGED. Верхняя длительность
доступна только при согласованном терминальном измерении текущей страницы того же run/user/status;
без него — «Нет данных». На другой странице измерение может быть недоступно.
Токены AI_FINAL_CONTEXT и `estimated_*` обозначены как оценки, отдельно от provider usage.

Security API делает COUNT и ограниченный SELECT над UNION ALL двух канонических SQL-проекций,
с серверными фильтрами и порядком `(createdAt DESC,id DESC)`. Возвращает `id`, `eventType`,
`actorType`, nullable `actorUserId/subjectUserId`, `status`, nullable safe `errorCode`, `createdAt`,
`source=security_audit|role_change_audit`, nullable `oldRole/newRole`.
Envelope, metadata, legacy correlation и произвольные исключения вообще не выбираются.
Исторические RoleChangeAudit остаются проекциями реальных записей; v1 envelope и связи им не выдумываются.
Actor и subject не смешиваются; anonymous/неизвестная идентичность явно отображается.

### Ограниченное окно Agent Activity

Переиспользуется LOG.4 `timeline_jsonl.read_window`: только настроенный сервером файл и известные
архивы, максимум 6 файлов × 128 KiB, 4096 строк, 1024 совпадения. Все v1 проходят registry/policy,
v0, malformed/незавершённые строки учитываются как ограничения и не выдаются raw. Произвольный
JSONL не становится API. Нет filesystem IO в event loop; symlink/non-regular ограничения LOG.4 сохранены.

Выдаются только category=agent и совпадения серверных фильтров. Идентичные event_id дедуплицируются;
противоречивые копии одного ID исключаются, их число показывается как conflicts.
Список упорядочен по `(created_at DESC,event_id DESC)`; это порядок представления, не доказательство
причинности и не глобальный sequence. Страница до 100 событий и 480 KiB сериализованных entries
плюс небольшая служебная часть, всё окно ограничено 1024 совпадениями reader.

Курсор использует bounded snapshot-механику LOG.4, привязан к фильтрам и cutoff; digest — идентификатор
представления, не полномочие доступа. При изменении видимого набора/ротации возвращается 409
`TIMELINE_CHANGED`, при некорректном курсоре — 422 `TIMELINE_CURSOR_INVALID`.
Полнота всегда `unknown` либо `partial`, включая отсутствующий файл и достигнутые лимиты.
`has_more=false` означает конец доступного окна, а не конец всей истории. Полного поиска JSONL/архива нет.

### Timeline, загрузка и права

Порядок `entries` LOG.4 сохраняется без сортировки на frontend. Отображаются sources, direct_run /
operation_root, parent_event_id, local sequence с явной оговоркой, usage_event_id отдельных full/compact
попыток. Причинный предок на странице — ссылка; вне страницы — идентификатор с пояснением.
Из observed событий видны Context/Memory/RAG, retry, Stop, reconnect и фоновые задачи.
Новых tool-событий текущий registry не добавляет; отсутствующие этапы UI не выдумывает.
Конфликт causal order, причины unknown/partial и сведения об источниках показаны явно;
неизвестность потерь не превращается в подтверждённое отсутствие потерь.

Timeline запрашивает одну первую страницу LOG.4 и одну точную SQL-сводку через
`generation-runs?period=all&runId=...&page=1&pageSize=1`. Сводка usage — отдельное текущее чтение,
а не атомарный финансовый snapshot с cutoff Timeline. При переходе между страницами она не перезапрашивается;
ручное обновление перечитывает оба источника. TTFT/durations разных попыток не складываются.

Есть loading/empty/error, ручное обновление и серверная пагинация. При 409 прежняя цепочка страниц
становится недоступной: показано предложение повторить чтение с первой страницы. «Повторить»/
«Обновить» сбрасывают курсоры; автоматических повторов и polling нет. 403 скрывает результаты,
404 отображает отсутствие генерации, 422 предлагает проверить фильтры, 401 завершает локальную сессию.
403 от параллельной сводки также закрывает Timeline. Новые запросы и отображение привязаны к run,
фильтрам, странице, refresh и объекту текущего аккаунта. Поздние success/error другого контекста
игнорируются, включая старый 401; быстрый A → B → A сбрасывает цепочку курсоров.
Такая же изоляция аккаунтов добавлена в переиспользуемое административное чтение Activity/AI Usage.

| Роль | Общие списки и Timeline | Персональные Activity / AI Usage | Изменение ролей |
| --- | --- | --- | --- |
| Без сессии | Backend 401, интерфейс входа | Backend 401 | Backend 401 |
| user | Backend 403, frontend guard | Только свои данные, прежний контракт | Backend 403 |
| admin | Безопасное read-only представление | Только свои данные, прежний контракт | Backend 403 |
| owner | То же read-only представление | Только свои данные, прежний контракт | Прежние owner-only ограничения |

Frontend guards дополняют backend RBAC; роль проверяется заново на каждом запросе, отзыв проверен тестами.
Новые ответы не содержат email/password hash, текстов переписки/документов/Memory, idempotency keys,
серверных путей или произвольных exception messages. Frontend не рендерит raw JSON/envelope:
для метрик используется явный display allowlist. Доступ к экспорту из read-only роли не следует.

### Проверки LOG.5.1 и остаточные ограничения

- Полный frontend-прогон: **36 файлов, 246 passed / 10.40s**, exit 0. Включает 26 сценариев новых
  интерфейсов, существующие AdminShell/users/analytics, профильные страницы и остальную frontend-регрессию.
  В негативных тестах есть ожидаемые error logs; unhandled errors и предупреждений act не обнаружено.
- Профильный backend: **250 passed / 9.60s**, exit 0. Роли и отзыв, server filters/границы/пагинация,
  прямые usage-связи, nullable метрики без UTC inference, canonical security, privacy, Timeline,
  OpenAPI и прежние admin/profile endpoints. Новые синтетические usage-квитанции очищаются фикстурой,
  чтобы не загрязнять существующие тесты глобальной аналитики.
- ESLint: `npm run lint`, exit 0. Production: `npm run build -- --config e2e/observability.vite.config.ts`,
  включая `tsc -b`, exit 0. Тестовый Vite config сохраняет production build-настройки, отключает .env
  и application proxy; зависимости не устанавливались.
- Браузер: **4 passed / 9.3s**, Chromium headless, production preview с полностью перехваченным mock API;
  1440×1000 / 390×844 × light/dark. Проверены все новые разделы, cursor/SQL pagination, empty filter,
  TTFT/attempts, ручной restart после 409 и переходы к прежним Activity/AI Usage. Нет page errors,
  неожиданных API-запросов и горизонтального overflow. Скриншоты просмотрены.
  Python Playwright отсутствует; использован установленный проектный `@playwright/test`, без установки.
- `git diff --check` пройден; перед отдельным коммитом проверен staged-состав LOG.5.1: 24 файла,
  только реализация, профильные тесты/браузерные фикстуры и эта документация.

Команды воспроизведения (из соответствующей директории):

```bash
# frontend
npm test -- --reporter=dot
npm run lint
npm run build -- --config e2e/observability.vite.config.ts
./node_modules/.bin/playwright test --config playwright.observability.config.ts

# backend
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q --tb=short --show-capture=no \
  tests/test_admin_analytics.py tests/test_admin_users.py tests/test_security_audit.py \
  tests/test_profile.py tests/test_admin_observability.py tests/test_generation_timeline.py \
  tests/test_backend_contracts.py tests/test_event_contracts.py
```

Это полный frontend-прогон и профильная backend-приёмка; полный backend/PostgreSQL/S3,
нагрузочные проверки, реальные AI, рабочая БД и пользовательские данные не использовались.
Ограничения best effort/окна/unknown и отдельного времени чтения сводки сохраняются.
SQL offset/COUNT могут дорожать на больших историях; performance-инфраструктура/индексы этим этапом
не менялись. Блокеров LOG.5.1 в проверенном объёме нет; готово к LOG.5.2, который не начат.
Применены skill-router, Frontend Design, TDD, Webapp Testing и Verification Before Completion.
В рамках LOG.1 блокеров не выявлено; ограничения физической доставки, retention, полного аудита и
долговременного хранения v1-связей остаются границами последующих этапов. Результаты LOG.1.1 приведены ниже.

## LOG.1.1 — серверный контекст

`backend/app/core/diagnostic_context.py` содержит frozen DiagnosticContext и два ContextVar: текущие
неизменяемые связи и локальный immutable cursor. Глобального изменяемого current request нет.
Контекст содержит только проверенные UUID: operation/request, owner, run/conversation/project, usage,
parent и instance. Он не содержит HTTP Request, SQLAlchemy Session, содержимого сообщений или ресурсов IO.
Диагностические ID не участвуют в проверке прав и не используются как ключи бизнес-операций.

| Идентификатор | Создание и передача LOG.1.1 |
| --- | --- |
| correlation_id | Новый UUIDv4 middleware для новой логической операции; не X-Request-ID и не его hash |
| request_id | Отдельный UUIDv4 каждого HTTP-запроса, включая Stop, reconnect и повторную доставку |
| generation_run_id | Связь добавляется только после существующей проверки/создания GenerationRun; до этого null |
| usage_event_id | Тот же UUID конкретной существующей платной попытки, который используется AIUsageEvent; отдельный для compact retry |
| event_id | Новый server UUIDv4 каждого отправленного envelope v1 |
| parent_event_id | Предыдущее успешно переданное logger событие текущего локального пути или наблюдаемый предшественник при передаче задачи; иначе null |
| sequence | Локальный счётчик диагностических событий; не NDJSON/delta sequence и не глобальный порядок |
| instance_id | UUID текущего Python-процесса из контракта LOG.1; после перезапуска другой |

X-Request-ID сохраняет прежнюю генерацию/отражение, остаётся в HTTP/NDJSON и исторических SQL-полях.
Ключи идемпотентности и бюджетов вычисляются из прежних входов. Ни middleware, ни logger не подставляют
в них новые diagnostic ID. Даже клиентский UUID не принимается как внутренний operation/request ID.
Внешняя legacy correlation_id и `diagnostic.correlation_id` имеют разные, явно разделённые значения.

### Lifecycle и границы задач

Middleware входит в diagnostic_scope, сохраняет снимок в request.state только для завершения текущего
HTTP и всегда сбрасывает ContextVar в finally — при успехе, исключении и cancellation.
После подтверждённой привязки GenerationRun endpoint обновляет только этот request-scoped снимок.
HTTP_REQUEST сохраняет прежнюю семантику времени до заголовков, не длительность всей генерации/доставки.
Обработчик неожиданной ошибки может восстановить безопасный снимок из request.state, затем также его сбрасывает.

При подготовке запроса ContextVar доступен существующим prepare attachments/documents, Context Builder,
Memory Retrieval, KB/RAG и Branch Summary. AnyIO и asyncio.to_thread копируют его в рабочий поток.
Новых вызовов этих функций, событий на streaming delta, запросов БД или AI-вызовов ради корреляции нет.
Branch Summary, title, document/file AI и Memory Extraction получают свой usage ID через существующий
paid completion boundary. Groq/Gemini streaming получают отдельный ID на каждую попытку. AI_USAGE выводит
этот же ID, включая вспомогательные вызовы до появления GenerationRun, но SQL correlation_id не меняется.
Deferred запись AI Usage захватывает именно её usage_event_id, даже когда scope платного completion уже
завершён; ошибки синхронного/deferred сохранения также сохраняют этот ID в диагностике.

ChatGenerationSpec, GenerationTaskManager и MemoryJob передают неизменяемые снимки явно.
В GenerationTaskManager worker запускается в собственной области; disconnect лишь закрывает подписку.
Stop/reconnect не меняют context уже работающего исполнителя. Отдельные deferred SQL writes также
получают снимок и собственную область; механизм физической записи остался прежним.

MemoryJob захватывает контекст при submit, а не при последующем pump. Каждый запуск/ошибка/shutdown
использует именно его область. Задание без контекста явно очищает унаследованное значение предыдущего
задания. Тот же root/request/run сохраняется при извлечении Memory после публикации done; отдельный
usage ID относится к Memory AI. Существующее ожидание done, FIFO и durable receipt не меняются.

Timeout-драйвер генерации создаёт новую asyncio.Task на каждый anext и отдельную cleanup task.
Поэтому contextualize_stream устанавливает контекст только на время конкретного anext/aclose,
сбрасывает его **до yield**, а локальный cursor хранит в самом итераторе. ContextVar token не пересекает
границы задач. Это действует и для подписки, и для Groq/Gemini, в том числе при отмене/ошибке/закрытии.

Снимок дочерней задачи может ссылаться на наблюдаемое событие родителя. Отправка logger не доказывает
durable commit: recorded_at остаётся null. Неудачная/отброшенная запись не становится новым parent.
Независимые дочерние задачи/потоки могут иметь одинаковые sequence; это не total order даже при одинаковом
request_id. Между перезапусками порядок не восстанавливается. Финансовые и NDJSON sequence не затронуты.

### Повторная доставка, retry/edit, reconnect и Stop

После существующих DB-проверок владельца и scope GenerationTaskManager связывает текущую доставку с run.
Активный worker хранит собственный context. Для завершённых/preflight runs manager хранит не более
1024 диагностических снимков с вытеснением старых; это cache, не новый источник истины или механизм очереди.
Cache не участвует в авторизации, admission, deduplication или принятии решения о запуске AI.

При известном снимке повторная идемпотентная доставка/reconnect/Stop сохраняет root и получает свежий
request_id текущего HTTP. Новый пользовательский retry/edit с новым существующим idempotency key создаёт
свою логическую операцию; внутренний compact retry сохраняет root и получает другой usage_event_id.
Связь run-owner-conversation проверяется до повторного использования root. Контекст другой области не
заимствуется. HTTP Request и Session не переносятся в worker ради диагностических данных.

После перезапуска, вытеснения cache или для исторического run исходный серверный root **неизвестен**.
Текущий HTTP получает новый root с подтверждённым generation_run_id и nullable parent; это частичный
trace текущей доставки, не восстановленная исходная операция. Не выводить root из старого SQL correlation_id,
клиентского заголовка или бюджетного ключа; не повторять AI для восстановления. Наличие run-связи не
означает полноту timeline. Никакой root не возвращается в API и не даёт доступ к чужим ресурсам.

### Формат и privacy

В legacy JSONL при наличии контекста появляется `diagnostic` — целый валидированный envelope v1.
Его metadata повторяет только уже разрешённые для типа безопасные поля; корневые legacy поля сохраняют
значение и имена. Исторический run_id не считается сам по себе подтверждённой v1-связью: например, при
ошибке БД до scope validation `diagnostic.generation_run_id` может оставаться null.
События вне нового контекста сохраняют v0; standalone serialize_event(v1) также поддерживается.

Production formatter проверяет вложенный envelope повторно и сверяет тип/уровень с legacy-проекцией.
Произвольные поля/секреты нельзя протащить через diagnostic. Сохранены 4 KiB metadata и **8 KiB всей
итоговой строки**, включая обе проекции. При превышении строка безопасно отбрасывается без усечения,
исходный payload не выводится. Потери по-прежнему best effort, bounded writers не добавлены.
Registry остаётся из 67 типов; в Prometheus labels остаются только зарегистрированные event/level пары.
Нет расширения profile/activity, административных API, OpenAPI или NDJSON.

### Требования LOG.2.1 — без миграций LOG.1.1

- Добавить nullable серверные diagnostic_correlation_id и origin_request_id к GenerationRun, при необходимости
  origin_instance_id/causal event reference; существующий correlation_id с прежним API-значением сохранить.
  Новые runs фиксировать вместе с существующей транзакцией; исторические значения не выдумывать.
- AIUsageEvent связать nullable generation_run_id и серверными diagnostic_correlation_id/request_id,
  сохранив id как существующий usage_event_id, расчёты стоимости и nullable tokens. Не переносить новые
  diagnostic ID в ledger identity, уникальные budget keys и idempotency constraints.
- Для будущих Activity/Security/Agent records предусмотреть versioned envelope links и timestamps с
  соответствующей гарантией записи. Нужны индексы для ограниченных серверных readers; legacy SQL projections
  не расширять автоматически и владельца по diagnostic ID не определять.
- Root после restart восстанавливать только из новых проверенных серверных полей. Parent/sequence и
  recorded_at восстанавливать только из фактически сохранённых событий, без фиктивного backfill.

### Проверки LOG.1.1

Новые тесты используют синтетические данные, изолированную SQLite и mock providers. Отдельные регрессии
подтверждены красными до реализации: отсутствие HTTP envelope и ContextVar token, пересекающий anext tasks.
Проверены preflight/main/auxiliary usage, replay/retry/edit/compact, Stop/reconnect/disconnect, Memory после done,
параллельные HTTP разных пользователей и диалогов одного владельца, AnyIO/deferred writes, последовательные
queue jobs, errors/cancellation, eviction/restart fallback, privacy и размер полной строки.
Итоговый профильный запуск: **376 passed in 14.29s**, exit 0, без предупреждений. Перед ним расширенный
набор выявил три незарегистрированных synthetic legacy ID в independent generation тестах. Их значения
разрешены только явно вызываемой тестовой фикстурой; все прежние assertions сохранены, production policy
не расширялась. Последняя red/green регрессия дополнительно закрыла передачу конкретного usage_event_id
в deferred SQL write после завершения caller scope. Повторный запуск ниже включает все эти исправления.

```bash
cd backend
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q --tb=short --show-capture=no \
  tests/test_diagnostic_context.py tests/test_event_contracts.py tests/test_observability.py \
  tests/test_runtime_health.py tests/test_groq_diagnostics.py tests/test_generation_diagnostics.py \
  tests/test_generation_runs.py tests/test_independent_generations.py tests/test_generation_reconnect.py \
  tests/test_generation_persistence.py tests/test_generation_orphan_recovery.py tests/test_project_generations.py \
  tests/test_memory_tasks.py tests/test_memory_extraction.py tests/test_memory_io.py \
  tests/test_memory_concurrency.py tests/test_memory_durable.py tests/test_ai_controls.py tests/test_ai_budget.py \
  tests/test_backend_contracts.py \
  tests/test_api.py::test_retries_rejected_history_with_compact_context \
  tests/test_api.py::test_branch_summary_contains_only_evicted_active_history \
  tests/test_api.py::test_branch_summary_metrics_follow_server_flags_and_log_completion_details \
  tests/test_api.py::test_branch_summary_growth_warning_does_not_reject_completed_summary \
  tests/test_api.py::test_branch_summary_rejects_length_finish_reason_but_keeps_metrics \
  tests/test_api.py::test_chat_context_builder_logs_context_token_breakdown
```

`git diff --check` пройден. Это профильный набор, не полный backend suite. PostgreSQL/S3, frontend,
Docker, browser/load и реальные AI/БД/журналы не использовались. Применены skill-router, Software Architecture,
TDD и Verification Before Completion. Блокеров LOG.1.1 в проверенном объёме не выявлено. К LOG.1.2 готово;
этап не начат. Долговременное восстановление исходного root требует LOG.2.1, как описано выше.

## LOG.1.2 — bounded writers и доставка

Исходная ревизия: `0f8bb0e9c3439400023fab1ec6006abe120d9bb1`, ветка `feat/logging-observability`.
Модульный монолит, один backend-процесс, прежние таблицы, API, NDJSON и финансовые ключи сохранены.
Новых зависимостей, миграций, брокеров, инфраструктуры и бизнес-событий нет.

### Архитектура и конфигурация

`telemetry_writer.py` — ограниченная потокобезопасная queue.Queue и один поток-владелец для каждого
из двух независимых sinks. Нет asyncio.Task/callback на каждое событие, unbounded executor backlog или
синхронного fallback для переполненной очереди. Producer выполняет только проверку, сериализацию и put_nowait.
В queue находятся immutable JSON-строки, а не Request/Session/ORM/exception/дескриптор или объект пользователя.

| Переменная окружения | По умолчанию | Допустимо |
| --- | --- | --- |
| OBSERVABILITY_SQL_QUEUE_CAPACITY | 1024 событий | 1–16384 |
| OBSERVABILITY_JSONL_QUEUE_CAPACITY | 2048 событий | 1–16384 |
| OBSERVABILITY_SQL_BATCH_SIZE | 50 | 1–min(SQL capacity, 500) |
| OBSERVABILITY_SQL_FLUSH_INTERVAL_SECONDS | 0.25 s | конечное число 0.01–10 |
| OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS | 3 s | конечное число 0.01–30 |

Settings.validate_observability проверяет значения до startup; рабочий .env не изменялся.
Queue capacity ограничивает ожидающие записи. Дополнительно writer владеет максимум одним batch:
50 SQL-событий или одной JSONL-строкой при настройках по умолчанию. Промежуточных неограниченных буферов нет.
Metadata остаётся до 4096 байт, полная JSONL-строка/SQL snapshot — до 8192 байт UTF-8 после сериализации.

### Гарантии разных путей

| Данные | Путь LOG.1.2 |
| --- | --- |
| ActivityEvent с best_effort из registry | SQL queue → один batch writer, допускается контролируемая потеря |
| Файловая техническая диагностика | Проверенный снимок → JSONL queue → один файловый writer |
| AIUsageEvent | Отдельная операционная запись, не loss queue; сохраняются прежние SQL/error/idempotency semantics |
| Budget ledger, GenerationRun, MemoryExtractionRun | Прежние бизнес-транзакции и владельцы операций, в telemetry queue не направляются |
| RoleChangeAudit и critical_audit | Прежний транзакционный аудит; даже Activity-проекция admin.role_changed сохраняет немедленный путь |

record_activity_event возвращает **принятие**, не подтверждение commit. Activity видна в profile/admin
после batch flush, обычно до 250 ms без учёта задержки БД. Формат ответов и ограничения доступа не меняются.
Чтение этих API не делает дополнительный flush. Тесты, проверяющие сохранение Activity, явно ожидают drain
вместо ослабления проверок. _defer и его неограниченный _pending_writes удалены.

Async-точки AI Usage используют ожидаемый _log_ai_usage_async в AnyIO с limiter=1. Для title и прежних
defer_persistence вызовов сохранена необходимость дать caller завершить собственную транзакцию: отдельный
операционный путь допускает максимум **4** pending задачи, при насыщении producer await-ит admission до
создания следующей задачи. В задачах остаются нормализованные token scalars и параметры записи, не ответ AI.
Это не best-effort mailbox: overflow/drop/3-second discard к нему не применяются. Существующий обработчик
ошибок AI Usage и дедупликация по id сохранены, новая гарантия durable commit поверх старой не заявляется.
Совместимый синхронный defer_ai_usage_event не создаёт задач и выполняет запись непосредственно;
application async callsites используют новый ожидаемый путь.

### Снимки, batch и SQL failures

activity_telemetry.py проверяет event_type/guarantee, resource enum, UUID, status и envelope v1 **до** queue.
Activity id равен сгенерированному event_id; created_at, parent, sequence и все доступные связи фиксируются
у producer. При принятии обновляется его локальный cursor. Writer не берёт ContextVar случайного запроса.
БД пока хранит только существующие колонки ActivityEvent: полный diagnostic envelope в SQL не добавлен.
Поддерживаются прежние nullable поля; неизвестный клиентский legacy correlation_id сохраняется как null,
а не как выдуманный server root. Валидный UUID/явно доверенный технический идентификатор не переименовывается.
Новые server correlation/request/run links остаются в снимке; долговременная SQL-корреляция требует LOG.2.1.

Batch отправляется при достижении размера, истечении интервала при непустом batch, explicit flush или stop.
Все Session acquisition/execute/commit/rollback/close выполняются в одном SQL writer thread. Нормальный batch —
одна транзакция INSERT ... ON CONFLICT(id) DO NOTHING, используя имеющийся PK SQLite/PostgreSQL.
Повторная доставка того же снимка не создаёт новую строку. written_total считает новые физические вставки,
а не уже существующие PK, принятые повторно.

Retry: максимум три попытки, backoff 25/50 ms в writer thread. Только подтверждённые transient codes:
SQLite BUSY/LOCKED и PostgreSQL 40001/40P01/55P03. Нет retries по тексту исключения, arbitrary exception или
бесконечного retry backlog. После неоднозначной ошибки commit batch автоматически не повторяется даже
при стабильных ID; результат отмечается unknown_commit и может требовать сверки. Это не доказанная потеря.

При IntegrityError batch откатывается, затем соседние валидные строки сохраняются ограниченным fallback:
не более batch_size отдельных транзакций после первоначальной неудачной. Неизвестный/повреждённый snapshot
отклоняется отдельно, ошибки FK не останавливают последующие batches. Частичные подтверждённые вставки
учитываются отдельно от оставшихся неподтверждённых. Никаких raw SQL/exception payload в ошибочных логах нет.

### JSONL, переполнение и независимость

jsonl_telemetry.py получает уже отформатированный SafeProductionFormatter снимок. Legacy-проекция и
diagnostic v1 сохраняются вместе в одной строке; timestamp/created_at не заменяются временем physical write.
Тот же размерный RotatingFileHandler открывается/ротируется/закрывается только writer thread.
Старый синхронный file handler заменяется, повторная регистрация одинаковой конфигурации не создаёт дублей.
Прежняя конфигурация console/root logger не является новым file sink; её инфраструктура не менялась.

Запись одной ограниченной UTF-8 строки выполняется последовательно. При частичном failed append writer
пытается откатить только этот незавершённый append к известному offset. Если откат невозможен, descriptor
помечается неисправным: последующие append не продолжают повреждённую строку. fsync/durable filesystem
гарантия не добавлялась. ENOSPC и прочие FS-ошибки учитываются метриками без logging.handleError/stderr
с исходным payload. Ошибка writer не логируется в собственную очередь.

При full/closed очереди новое событие отклоняется немедленно, счётчик reason растёт; retry-задач и blocking
fallback нет. SQL и JSONL имеют разные очереди/потоки: отказ PostgreSQL не мешает файлу, отказ диска не
останавливает SQL. Некритичные очереди не обещают durable delivery при crash/kill.
Retention, time rotation, gzip, quotas и автоматическая очистка не менялись — это LOG.6.

### Startup, drain и shutdown

Lifecycle запускает writers до recovery/ready diagnostics. Ошибка дальнейшего startup также закрывает их.
После APPLICATION_SHUTDOWN завершаются generation producers, включая физическую finalization после grace
timeout, затем Memory и cleanup, клиент провайдера и операционный AI Usage. До этого очереди принимают
финальные события. После stop обе очереди закрыты для producers и дренируются параллельно.

Три секунды — предел **ожидания некритичного drain**, не обещание общего shutdown. После deadline
необработанная очередь отбрасывается с reason=drain_timeout. Уже выполняющийся OS/DB вызов не считается
успешным или завершённым и не прерывается закрытием чужого ресурса. Writer остаётся draining/inflight,
завершает текущую физическую операцию и сам закрывает ресурс, когда вызов вернётся. Даже logging.shutdown
не закрывает живой file descriptor из main thread. Повторный owner для ещё живого sink не запускается.

Нормальный drain завершает потоки и Session. Отмена async-ожидания не означает остановку worker thread;
lifecycle-координаторы используют существующий cancellation drain. Ожидание операционных producers/AI Usage
может быть больше трёх секунд: их корректность не приносится в жертву telemetry timeout. Зависший kernel/
driver вызов нельзя безопасно остановить средствами thread; daemon-поток не обещает flush при kill процесса.

### Метрики

telemetry_metrics.py использует существующий Prometheus registry. Labels только sink=sql/jsonl и фиксированный
reason: overflow, closed, invalid, write_error, unknown_commit, drain_timeout. Идентификаторов или exception text нет.
Отказ метрик перехватывается, не вызывает сбой приложения или повторное логирование.

| Метрика | Значение |
| --- | --- |
| velorian_logging_queue_size / queue_capacity | Ожидающие события / вместимость |
| velorian_logging_inflight | Batch, которым сейчас владеет writer |
| velorian_logging_writer_state | 0 stopped, 1 running, 2 draining |
| velorian_logging_accepted_total | Принятые в очередь события |
| velorian_logging_written_total | Подтверждённые физические inserts/line writes |
| velorian_logging_dropped_total{sink,reason} | Отказы до принятия, потерянные или неподтверждённые записи; unknown_commit не доказывает отсутствие данных |
| velorian_logging_write_errors_total{sink,reason} | Ошибки writer |
| velorian_logging_write_seconds | Длительность физической операции batch |
| velorian_logging_sql_batch_size | Фактический размер SQL batch |

Прежний velorian_technical_events_total не дублируется и не превращается в счётчик успешных file writes.

### Проверки и ограничения

Новые тесты используют изолированную SQLite, tmp_path, synthetic providers, управляемые threading.Event и
имитации SQL/FS failures. Не заполняют диск, не используют реальный AI, рабочую БД/.env/backend/data или S3.
Проверены queue bounds для обоих sinks, отсутствие per-event task growth, flush по всем условиям,
stable-ID replay, FK poison isolation, rollback, ambiguous commit, finite retry, cross-thread producers,
privacy/context snapshots, независимость sinks, startup/shutdown и producer grace timeout.
Существующие проверки Activity/JSONL дополнены только ожиданием физического flush и регистрацией synthetic
legacy IDs, assertions не ослаблены. Аудит ролей, AI accounting, бюджетные guards и API входят в профильный набор.

Итоговый профильный запуск: **431 passed in 17.20s**, exit 0, без предупреждений.

| Синтетический сценарий | Измеренный результат |
| --- | --- |
| Оба writer callbacks удерживаются threading.Event; 5 heartbeat sleep(10 ms) | Максимальная дополнительная задержка event loop **1.090 ms** |
| После освобождения callbacks — shutdown обеих тестовых очередей | Drain **2.438 ms** |
| 120 реальных Activity INSERT в изолированной SQLite, batch 50/50/20 | **3 commit-транзакции**, 120 вставок |
| Capacity=2, один in-flight, ещё два ожидают; 1000 новых submit | 1000 немедленных отказов overflow на каждый проверенный sink; новых asyncio.Task нет |
| Неопределённый ответ commit, который реально применился | 1 commit, автоматического повтора нет; явная сверка/replay фиксированного PK не создаёт дубля |

Замеры воспроизводятся test_synthetic_measurements_no_loop_stall_and_batched_transactions; контролируемое
блокирование callbacks не является тестом производительности реального диска/PostgreSQL или production-нагрузки.

```bash
cd backend
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q -s --tb=short --show-capture=no \
  tests/test_admin_analytics.py tests/test_admin_users.py tests/test_telemetry_writers.py \
  tests/test_observability.py tests/test_diagnostic_context.py tests/test_event_contracts.py \
  tests/test_runtime_health.py tests/test_groq_diagnostics.py tests/test_generation_diagnostics.py \
  tests/test_generation_runs.py tests/test_independent_generations.py tests/test_generation_reconnect.py \
  tests/test_generation_persistence.py tests/test_generation_orphan_recovery.py tests/test_project_generations.py \
  tests/test_memory_tasks.py tests/test_memory_extraction.py tests/test_memory_io.py \
  tests/test_memory_concurrency.py tests/test_memory_durable.py tests/test_ai_controls.py tests/test_ai_budget.py \
  tests/test_backend_contracts.py tests/test_projects_api.py tests/test_profile.py \
  tests/test_api.py::test_retries_rejected_history_with_compact_context \
  tests/test_api.py::test_branch_summary_contains_only_evicted_active_history \
  tests/test_api.py::test_branch_summary_metrics_follow_server_flags_and_log_completion_details \
  tests/test_api.py::test_branch_summary_growth_warning_does_not_reject_completed_summary \
  tests/test_api.py::test_branch_summary_rejects_length_finish_reason_but_keeps_metrics \
  tests/test_api.py::test_chat_context_builder_logs_context_token_breakdown
```

Порядок admin analytics/users соответствует обычной начальной collection: эти существующие тесты имеют
общие seed-данные/единственного owner и очистку роли, поэтому перестановка после profile/projects загрязняла
их исходные предположения. Assertions и бизнес-код аналитики не менялись ради прохождения.
Регрессия title usage внутри незавершённой caller-транзакции сохранена и проходит в операционном пути.
Наличие bounded writer предварительно проверено красным тестом. `git diff --check` пройден.
Это профильная приёмка, не полный backend/production load test. Полный PostgreSQL/S3, frontend, Docker и
браузер не запускались. Локальные SQL-операции/retry/ambiguous acknowledgement проверяются SQLite и controlled
faults; vendor-specific PostgreSQL integration не заявляется. Новых схемных гарантий, требующих PG migration,
этот этап не вводит. Расширенные SQL links/envelope persistence — LOG.2.1, retention/quota — LOG.6.
Блокеров LOG.1.2 в проверенном объёме не выявлено. К LOG.2.1 готово, этап не начат.
Применены skill-router, Software Architecture, TDD и Verification Before Completion.

## LOG.2.1 — долговременная SQL-корреляция

Исходная ревизия `0f04606ac6957adc66f787718a6d05824d0ab75f`, та же ветка.
Добавочная миграция `20261224_01_diagnostic_links` расширяет только три существующие таблицы.
Новые таблицы, FK, каскады, endpoints, UI, типы событий, Security Audit, Agent Activity и retention не вводятся.
Секции выше описывают состояние прежних LOG.1.x; ограничения отсутствия SQL links/envelope заменены этим разделом.

| Таблица | Новые nullable поля |
| --- | --- |
| generation_runs | diagnostic_correlation_id, origin_request_id, origin_instance_id: VARCHAR(36) |
| ai_usage_events | diagnostic_correlation_id, request_id, generation_run_id: VARCHAR(36) |
| activity_events | diagnostic_correlation_id, request_id, generation_run_id: VARCHAR(36); diagnostic_schema_version: SMALLINT; diagnostic_envelope: TEXT; recorded_at: timezone DateTime |

У UUID-колонок CHECK nullable/длина=36; канонический ненулевой UUID дополнительно проверяется общим
контрактом перед записью. Schema version — NULL/1. Предел envelope — 8192 **UTF-8 байта**: SQLite
`length(CAST(... AS BLOB))`, PostgreSQL `octet_length`. Оба dialect используют одинаковую v1-валидацию
writer перед IO; VARCHAR(36) сам по себе в SQLite не ограничивает длину. UTC created_at сохраняется в
каноническом envelope. recorded_at остаётся NULL: insert/время транзакции/acknowledgement не объявляются
точным временем durable commit. SQL-строка старой версии не становится v1 только из-за наличия колонок.

Индексы: generation_runs(diagnostic_correlation_id); для Activity/AI Usage по
(diagnostic_correlation_id, created_at, id) и (generation_run_id, created_at, id).
Root/request/sequence не уникальны. Новые entity-ссылки логические: они не требуют существования записи
на момент отложенного INSERT, не дают права доступа и не удаляют usage/event вместе с run.
Прежние PK, idempotency constraints, legacy correlation_id, профили/аналитика и финансовые суммы не меняются.
Parent, actor/subject, project/conversation, usage, sequence и instance остаются в envelope, без новых индексов.

### Происхождение и restart

Origin-контекст серверного запроса записывается вместе с созданием GenerationRun в существующей
транзакции. Конкурентный duplicate получает данные выигравшей строки. Stop/reconnect и повторная доставка
не перезаписывают origin; текущие HTTP request/instance IDs независимы от первоначальных.
Endpoint передаёт в manager уже загруженный после owner/scope-проверок ORM run; новых SQL-запросов в
диагностическом методе manager нет. Root переживает restart/cache eviction; cache не источник истины.
Исторические NULL не заполняются при позднем bind: частичный trace доставки не становится origin.
Project/run owner checks, X-Request-ID, admission, NDJSON и порядок MemoryJob остаются прежними.

AI Usage снимает контекст до owned task/thread. Optional links повторно валидируются отдельно от
финансовой записи; отсутствующий, некорректный или чужой scope даёт NULL links, сохраняя usage/tokens/cost.
AIUsageEvent.id остаётся usage_event_id попытки. Вызовы до появления GenerationRun сохраняют root и NULL run;
поздних UPDATE по совпадению correlation/time/key нет. Операционный writer не переносится в lossy queue.
Исторические rows не обновляются, null cost/tokens не заменяются нулями; ledger и receipts не меняются.

### Envelope и идемпотентность

Существующий immutable queue snapshot сохраняется целиком с SQL-проекциями в одной транзакции.
Повторная доставка не вызывает build_event: Activity.id уже равен envelope.event_id. Перед INSERT проверяются
v1, row/envelope identity, timestamp, user, type/status, privacy и размеры; recorded_at в producer snapshot
не принимается как подтверждённая фиксация. Критический immediate Activity путь остаётся legacy/nullable,
а канонический RoleChangeAudit продолжает коммититься с изменением роли, вне best-effort очереди.

INSERT ... ON CONFLICT(id) DO NOTHING ... RETURNING id считает только реальные вставки (SQLite с RETURNING,
PostgreSQL); драйверный rowcount может быть -1 и больше не используется как число вставок. Один bounded
SELECT в той же batch-транзакции сравнивает канонический envelope и legacy resource-проекцию с первой записью.
При collision с иным содержимым первая запись сохраняется, invalid metric увеличивается и выдаётся
существующий ACTIVITY_EVENT_PERSIST_FAILED с фиксированным ValueError без payload/SQL/исходного exception.
Batch не получает новый ID, конфликт не превращается в overwrite. Прежние finite transient retry,
poison-row isolation, unknown_commit без автоматической переотправки и shutdown bounds сохранены.
Проверенная дедупликация не является обещанием exactly-once delivery при потере очереди/crash.

### Применение, риски и откат

Общий модуль diagnostic_migration задаёт CHECK/индексы и для ORM fresh create_all, и для ALTER существующих
таблиц. Миграция проверяет тип/длину, nullable/default, computed/identity, ожидаемые CHECK и точные колонки,
уникальность/условия существующих индексов. Неизвестное несовместимое состояние останавливает запуск;
простого `IF EXISTS → skip` нет. PostgreSQL reflection нормализует только форматирование и неявный ::text.
Повтор после частичной DDL допустим для совместимых уже созданных частей. Marker записывает существующий
run_migrations только после полного успеха. Массового backfill и перестройки SQLite-таблиц нет.

Production здесь не менялась. Перед применением: закрыть ingress, остановить **все** writers, выполнить
согласованный DB/S3 backup+verify существующим runbook, проверить свободное место и применить единственным
процессом штатный init_database. Не держать старую и новую версии одновременно. ALTER/индексы требуют
окна обслуживания (PostgreSQL DDL locks, SQLite write lock); при lock timeout остановиться, а не снимать
marker/constraints. Индексы расходуют диск и WAL, Activity растёт до дополнительных 8 KiB/событие плюс
индексы. Cleanup/retention остаются LOG.6, очередь не является durable spool.

Предпочтителен rollback приложения с сохранением добавленных nullable полей/индексов: старый writer
перестаёт сохранять диагностику, но не теряет бизнес-данные. Автоматический DROP/down не предусмотрен.
Старые recovery bundles с прежним точным списком миграций нельзя выдавать за совместимые новым restore;
использовать проверенную соответствующую ревизию и отдельный target/маршрут обновления. Проверки списка
миграций уже используют MIGRATIONS динамически; исключений для новой версии не добавлялось.

### Приёмка

Все данные синтетические; SQLite во временных файлах, PostgreSQL — отдельные disposable schemas в проекте
velorian-log21. Рабочая БД, dotenv, backend/data, реальный AI и S3 не использовались.

- Расширенная профильная матрица: **441 passed / 18.29s**, включая admin analytics/users, RoleChangeAudit,
  observability/contracts/writers, GenerationRun/Stop/reconnect, Memory, Projects, AI accounting/ledger/recovery.
- После последнего уточнения manager (передача авторизованного ORM snapshot без SQL fallback): **57 passed / 2.92s**.
- После уточнения границы commit и проверки отсутствующего CHECK: **33 passed / 0.89s** writer/storage tests.
- Финальный PostgreSQL-targeted запуск: **26 passed / 3.18s**: 11 новых storage/migration/concurrency сценариев
  действительно используют PostgreSQL, 13 ledger-тестов тоже PostgreSQL; 2 endpoint/unit origin-сценария
  используют изолированный SQLite приложения. Эти пересекающиеся наборы не суммируются.
- Конкурентное создание run дополнительно прошло SQLite; UTF-8 проверка на обоих dialect усилена до
  конкретного IntegrityError от CHECK, оба адресных запуска прошли.

Проверены fresh run_migrations/marker, history preservation, compatible partial DDL, несовместимые
колонка/индекс/CHECK, отсутствие marker при отказе, restart/cache eviction, неизменность origin,
конкурентные create/replay, collision, ambiguous commit, v1 roundtrip и optional-context accounting failure.
Полные backend/S3/frontend/browser/Docker-наборы не заявляются: это профильная приёмка LOG.2.1.
Сохраняются ограничения best-effort Activity, nullable recorded_at и неизвестного исторического root.

## LOG.2.2 — Security Audit

Исходная ревизия `d59a42886e29963398e8ba7d2d873f2f7a6d722c`. Согласованная добавочная миграция
`20261224_02_security_audit` использует существующий MIGRATIONS. User Activity, финансовые writers,
GenerationRun, Memory и Projects сохраняют прежнюю семантику. API просмотра, UI и retention не добавлены.

### Схема и контракт

`security_audit_events` хранит один канонический envelope v1 и SQL-проекции:

| Поля | Тип / ограничение |
| --- | --- |
| id | VARCHAR(36), PK; исходный event_id, без серверного default для replay |
| event_type, schema_version | VARCHAR(80), SMALLINT; семь типов ниже, версия 1 |
| actor_type | VARCHAR(12); user/agent/system/operator/anonymous |
| actor_user_id, subject_user_id | nullable VARCHAR(36); подтверждённые идентификаторы, без FK/каскадов |
| diagnostic_correlation_id, request_id, instance_id | nullable VARCHAR(36); серверный диагностический контекст |
| status, error_code | VARCHAR(16) success/denied; nullable VARCHAR(80) из allowlist |
| created_at, recorded_at | timezone DateTime; recorded_at nullable и пока NULL |
| envelope | TEXT NOT NULL, не более 8192 UTF-8 байт |

UUID проходят контракт v1; CHECK длины действует также в SQLite. Байтовый предел реализован через
SQLite length(CAST(envelope AS BLOB)) / PostgreSQL octet_length. created_at в envelope всегда UTC;
SQLite-проекция DateTime не хранит timezone. recorded_at не выдаёт INSERT/ack за точное время durable commit.
Метаданные содержат только source=http/cli. Произвольные entity links не принимаются этим writer.
Нет email, IP, паролей, JWT/cookies, CSRF, headers, пользовательского текста или исходных исключений.

Индексы: (created_at,id), (event_type,created_at,id), (actor_user_id,created_at,id),
(subject_user_id,created_at,id), (diagnostic_correlation_id,created_at,id). Root/request не уникальны.
RoleChangeAudit получает только nullable diagnostic_correlation_id/request_id/instance_id VARCHAR(36),
diagnostic_schema_version SMALLINT (NULL/1), CHECK и индекс (diagnostic_correlation_id,created_at,id).
Старый correlation_id не превращается в новый root; исторические поля не backfill-ятся.

### Реализованные факты и границы фиксации

Все семь типов зарегистрированы как security / critical_audit, destination=security_audit_store:
это непосредственный SQL-путь, а не очередь, допускающая потерю. Обязательность результата различается:

| Событие | Достоверный факт и транзакция |
| --- | --- |
| security.authentication | Неверные credentials: denied, actor/subject неизвестны, отдельная транзакция. Успех: проверенные credentials + подтверждённый аудит до выдачи auth cookies; при ошибке 503 без новых cookies |
| security.account_created | HTTP registration / CLI create-user и аудит в одной транзакции; subject=new user, actor anonymous/operator соответственно |
| security.session_ended | Backend обработал logout и сформировал очистку cookies; попытка отдельной записи, её отказ не препятствует logout |
| security.access_denied | Фактический AppError 401/403, включая role/admin checks; actor только после успешной JWT+User проверки, иначе anonymous |
| security.csrf_rejected | Отказ существующей CSRF-проверки middleware; токен/недоверенная идентичность не сохраняются |
| security.owner_assigned | CLI bootstrap-owner: UPDATE и обязательный аудит на одном соединении/в одной внешней транзакции |
| security.account_purged | Операторская offline-процедура: обезличивание, удаление аккаунта и новый аудит в одной транзакции; без UUID удалённого аккаунта |

`admin.role_changed` остаётся только в каноническом RoleChangeAudit: изменение роли и запись атомарны,
новый id совпадает с v1 event_id, диагностические поля валидируются до commit. В security_audit_events
второй записи смены роли нет. Прежняя Activity-проекция после commit не становится каноническим аудитом.
Отказ обязательной записи отменяет мутацию; отказ/переполнение некритичных SQL/JSONL sinks её не отменяет.
CLI actor=operator означает запуск существующей операторской процедуры, без вымышленной OS-идентичности.

Logout не означает отзыв всех JWT или получение ответа браузером. Успешная authentication не доказывает
получение cookies клиентом. mTLS/firewall отказы происходят до backend и здесь не регистрируются.
Невалидный payload, generic 404, rate-limit 429 и инфраструктурные ошибки не переименовываются в
подтверждённый отказ проверки credentials/прав; внешние журналы остаются отдельным источником.

### Отказы, ресурсы, повторная доставка

Denial-аудит использует независимую короткую транзакцию, вне rollback бизнес-запроса. Одновременно
допускаются не более двух аудиторских операций на процесс (общий semaphore с logout), без очереди и retry.
Async denial захватывает слот до создания owned task/thread; отмена запроса дожидается завершения SQL,
включая повторную отмену, и лишь затем освобождает слот. Logout выполняет запись синхронно в своём worker.
PostgreSQL SET LOCAL statement_timeout=1000ms / lock_timeout=500ms; SQLite busy_timeout=1000ms с
восстановлением исходного значения на том же физическом соединении до возврата в pool.
Ожидание соединения/соединение с PostgreSQL дополнительно ограничены существующими production settings
database_pool_timeout_seconds/database_connect_timeout_seconds; это не абсолютный deadline всего HTTP-запроса.
При насыщении или недоступности БД исходный отказ сохраняется, logout очищает cookies, запись может
отсутствовать. Счётчик velorian_security_audit_failures_total использует только фиксированные reason labels;
безопасный RUNTIME_LOG не содержит payload/SQL/исходного exception или прежнего диагностического контекста.

Replay передаёт исходный validated envelope/event_id, не вызывает make_event. PK и INSERT ON CONFLICT
DO NOTHING сохраняют первую строку при конкуренции/конфликте; конфликтующее содержимое не логируется.
Обязательный путь требует совпадения с исходным envelope, иначе операция прекращается. Неоднозначный
commit не вызывает автоматический retry/new ID; сверка/явная повторная доставка используют прежний ID.
Это не обещание exactly-once delivery при crash. UUID actor/subject проверяются с упорядоченными User
row locks; новые записи с отсутствующими/обезличенными пользователями отклоняются.
ORM update/delete и Session bulk SQL UPDATE/DELETE таблицы запрещены вне специального purge-преобразования.
Raw SQL привилегированного DBA/engine не защищён этими application guards: хранилище не tamper-proof.

### Purge и исторические данные

Существующее требование остановить **все** writers сохраняется. Затронутые Security Audit rows блокируются;
event_id/type/time/status/error и другие участники сохраняются. actor/subject удаляемого аккаунта обнуляются
и в SQL, и в JSON. Root/request/instance и остальные диагностические entity links затронутого envelope
очищаются. Преобразование по известным полям проходит parse/serialize v1; глобальной замены строк нет.
RoleChangeAudit сохраняет существующий анонимный placeholder вместо обязательных FK и прежние факты роли;
его новые root/request/instance и legacy correlation_id очищаются. Версия диагностической схемы сохраняется.
Новое account_purged получает независимый операторский контекст без UUID удаляемого пользователя.

Повторная доставка старого event_id не перезаписывает обезличенную запись. Доставка с новым ID и старым
actor/subject отклоняется. Другие участники и финансовая история AIUsageEvent/ledger/reservations сохраняются
по прежним правилам; их идентификаторы не объявляются удалёнными этим этапом. Исторические backup bundles,
внешние журналы и ранее экспортированные данные не очищаются; необходима отдельная операторская политика.

### Применение и ограничения отката

ORM create_all и MIGRATIONS используют общие CHECK/индексы. Совместимая частичная DDL (добавленные nullable
RoleChangeAudit поля, созданная таблица, часть индексов) безопасно проверяется и завершается при повторе.
Несовместимые колонки/типы/default/PK/CHECK/индексы останавливают миграцию без marker. Отсутствие обязательных
колонок/CHECK в вручную повреждённой новой таблице не исправляется догадками. Исторические строки сохранены,
массового backfill нет. ALTER/индексы требуют maintenance window, DDL/write locks и дополнительный диск/WAL.
Новая таблица растёт до 8 KiB/envelope плюс индексы; автоматического retention в LOG.2.2 нет.

Порядок production: остановить ingress и все writers, backup+verify по recovery runbook, проверить свободное
место, применить штатный init_database одним процессом, проверить миграционный marker и только затем
запускать согласованную версию. Не смешивать старые и новые writers. Автоматический destructive down не
предусмотрен; nullable поля/таблицу при rollback приложения сохранять. Старая версия не обеспечивает новый
обязательный аудит, поэтому возврат к ней требует закрытого ingress и отдельного решения оператора.
Совместимость recovery bundle определяется точным списком миграций по прежнему runbook.

### Проверки LOG.2.2

Все данные синтетические: временный SQLite приложения и disposable PostgreSQL schemas в отдельном
Compose-проекте velorian-log22. Рабочие .env/БД/backend/data, S3 и реальные AI-провайдеры не использовались.

- Финальная расширенная профильная матрица: **499 passed / 22.56s**; auth/admin, migrations/contracts,
  writers/overflow, контекст, GenerationRun/Stop/reconnect, Memory, Projects, accounting/ledger/recovery.
- После локального исправления необязательного lookup/rollback в logout: **57 passed / 4.71s**;
  security/storage, admin/closed-alpha и backend contracts. Новый тест предварительно падал;
  cookies теперь очищаются и при отказе этого lookup/rollback, без раскрытия ошибки БД.
- Адресный dual-dialect запуск: **22 passed / 4.95s**; 20 сценариев действительно используют PostgreSQL,
  два прежних endpoint/origin-теста — изолированный SQLite. Пересекающиеся наборы не суммируются.

Проверены исторические RoleChangeAudit и частичная DDL, повтор миграции, отказ без marker, UTF-8 CHECK,
конкурентный replay и payload collision, потеря commit acknowledgement, короткий lock timeout/следующая
транзакция, независимость denial от rollback, атомарность registration/CLI/bootstrap/role/purge и запрет
login без аудита. 1000 конкурентных denial-вызовов не создают более двух owned аудиторских задач;
повторная отмена не освобождает слот раньше SQL. Проверены privacy/context isolation, насыщение
некритичных sinks, обезличивание SQL/envelope без потери другого участника и фактов роли, stale replay
и сохранение usage cost/ledger/reservations. Старый migration-marker тест привязан к своей версии
LOG.2.1 вместо предположения «последняя миграция», его проверка отказа сохранена.
Полный backend/frontend/browser/load прогон не заявляется. LOG.2.3 не начат.
Применены skill-router, Software Architecture, TDD и Verification Before Completion.

## LOG.2.3 — пользовательская активность

Исходная ревизия `cb473bfd084939c9ad4168d4692cdadf14d4bd1a`, ветка feat/logging-observability.
Используются прежние activity_events, registry v1, immutable queue snapshot и bounded SQL writer.
Миграций, новых API, frontend tracking, зависимостей и отдельной системы доставки нет.
Раздел описывает LOG.2.3; предыдущие разделы сохраняют результаты соответствующих этапов.

### Каталог и точки регистрации

Все 34 User Activity типа имеют category=user, actor_type=user, destination=activity_store,
guarantee=best_effort. Прежние 18 имён сохранены; 16 новых введены только для действий без существующего
подходящего типа. События INFO; новые точки публикуют только подтверждённый success, не каждое обращение.

| Типы | Точки регистрации / смысл |
| --- | --- |
| auth.registered, auth.login, auth.logout | auth_routes: прежние проекции регистрации, успешного входа и logout известного пользователя |
| conversation.created, conversation.deleted, conversation.restored | conversation_routes: создание, перенос в корзину, восстановление |
| conversation.renamed, conversation.project_changed | Там же: фактическое изменение названия / принадлежности пустого диалога |
| conversation.purged | Явные single/bulk trash endpoints после удаления соответствующей DB-записи; не фоновый expiry |
| message.sent, message.edited, message.retried | generation_routes._start_chat: сохранён новый user-message/вариант и новый GenerationRun; не обещание успеха AI |
| message.rated, message.rating_deleted | ratings: сохранение изменившейся оценки/комментария и удаление существующей оценки; значения/текст не копируются |
| generation.stopped | Stop endpoint: не терминальный до вызова run действительно завершился как stopped, в том числе через worker cancellation |
| project.created, project.renamed, project.archived, project.restored, project.deleted | Прежний _record_change после успешного project service/transaction; добавлена project-связь |
| knowledge.created | Manual/source creation и сохранение нового KB item из attachment; прежнее имя переиспользовано |
| knowledge.file_uploaded, knowledge.file_replaced | Подтверждённое сохранение загрузки / новой файловой версии KB |
| knowledge.updated, knowledge.deleted, knowledge.restored | Изменение KB item, корзина, восстановление; восстановление через повторное attachment-save использует knowledge.restored |
| knowledge.saved_from_message | Сохранение оценённого ответа и связанных элементов при фактическом изменении состояния |
| knowledge.purged | Явные single/bulk KB trash endpoints после подтверждённого удаления записи |
| approach.created, approach.updated, approach.archived, approach.deleted | Оба существующих API (/approaches и /knowledge/approaches); DELETE связанного подхода означает archive, а не физическое удаление |
| file.uploaded, file.generated | Прежние точки: принятые вложения/automatic paste сообщения и сохранённый результат файлового запроса либо explicit Markdown conversion; отдельный trace AI-агента не добавлен |

Профиль предоставляет чтение статистики/активности/security, а не изменение профиля: polling этих API не
логируется. Нет событий на list/get/reconnect, каждую HTTP-доставку, streaming delta или нажатия клавиш.
Context Builder, Memory, RAG, внутренние AI retry и generation telemetry этим этапом не расширяются.
RoleChangeAudit и security.* остаются независимыми каноническими записями LOG.2.2; AI Usage/ledger не
проходят через Activity queue. User file.generated — прежняя проекция результата пользовательского
запроса, не утверждение, что пользователь выполнил внутреннюю операцию AI вручную.

### Семантика, субъекты и корреляция

Новые HTTP-события используют проверенного текущего User: row.user_id, envelope.user_id,
actor_user_id и subject_user_id совпадают. Subject здесь пользователь, чей ресурс изменён;
сам ресурс задан resource_type/resource_id. У неизвестного logout-пользователя прежняя Activity-проекция
не создаётся; отдельный Security Audit сохраняет свою семантику. Client-supplied UUID не заменяет проверку прав.

Scope передаётся только после существующей owner/scope-проверки. Conversation mutations содержат
conversation_id и текущий project_id (после unassign — NULL); Projects — project_id. Сохранение из
message/attachment, оценка и Markdown conversion получают conversation/project из уже проверенного
JOIN, через contains_eager без дополнительного диагностического SQL-запроса. Новые send/edit/retry
также содержат generation_run_id и origin root. Stop связывается с run/conversation; неподтверждённый
project остаётся NULL. Глобальные KB/approach mutations не получают вымышленную связь с диалогом.

Snapshot снимает серверные correlation_id/request_id/instance_id и UTC created_at до queue/thread;
чужой user-контекст отвергается. Явный scope не расширяется данными из недоверенного HTTP body.
Writer повторно валидирует v1 и согласованность actor/subject с row.user_id. Исторический nullable
actor/subject остаётся nullable при replay, без массового обновления и выдуманного происхождения.
recorded_at по-прежнему NULL; enqueue/INSERT/flush не выдаются за точное время durable commit.

Публикация происходит после commit соответствующей бизнес-операции. Сообщение может быть принято,
а последующая генерация — завершиться ошибкой: message.sent отражает первый факт. Ошибки, rollback,
попытки доступа к чужому ресурсу не порождают ложный success. Подтверждённые security denials остаются
в Security Audit; этот этап не создаёт дублирующий поток User Activity ошибок. Контрактные статусы
success/error прежних типов сохранены, но искусственные error-события не добавлены.

Повторные rename/assignment/rating/approach archive без изменения состояния и повторное сохранение
неизменённого rated KB не создают новую Activity. Terminal Stop — no-op. Новый X-Request-ID для retry
или edit — самостоятельное действие; повторный ключ существующего run и reconnect не создают ещё одно.
Обычные create/upload API не становятся идемпотентными: отдельный реально созданный ресурс/файловая
версия отражается отдельным событием даже при сходном payload.

### Доставка, конфиденциальность и purge

Размеры очередей, batch/flush/shutdown, метрики, finite transient retries и poison-row isolation
сохранены. Replay передаёт исходный snapshot/event_id, не строит новый envelope. PK и сравнение первой
канонической записи сохраняют идемпотентность и обнаружение collision без вывода payload.
Crash/overflow/отказ SQL может потерять Activity; exactly-once и durable spool не обещаются.
Основная операция не зависит от успешного enqueue/SQL writer; её commit не откатывается из-за Activity.

В batch-транзакции writer проверяет живые user identities, блокируя их в порядке UUID. PostgreSQL
FOR KEY SHARE предотвращает DELETE/изменение ключа, не блокируя обычное изменение роли. SQLite использует
свои прежние write serialization/retry и обязательную offline-процедуру purge. Batch остаётся ограниченным;
запросов проверки не больше числа разных пользователей batch. Транзакция не охватывает внешний AI/IO.
Отсутствующие и anonymized-placeholder пользователи отклоняются с dropped{reason=invalid}; повтор SQL
не умножает этот счётчик, unknown_commit не учитывает те же отклонённые строки второй раз.

Envelope не содержит title/name, filenames, комментарий оценки, сообщение/prompt/ответ AI,
Memory/KB/document content, headers, credentials или их хеши. Новые типы не имеют свободной metadata.
Privacy/UTF-8 лимиты v1 и SQL envelope limits LOG.2.1 сохранены. Публичные profile/admin проекции не расширены.

Оператор обязан остановить все writers, включая прежние процессы и незавершённую доставку, до purge.
В согласованной транзакции purge теперь явно DELETE-ит ActivityEvent с user_id удаляемого аккаунта,
включая его legacy/role Activity-проекции, до удаления User; одного FK SET NULL недостаточно для envelope.
Ошибка обязательного purge-аудита откатывает и удаление Activity. Канонический Security Audit обезличивается
по LOG.2.2; финансовая история сохраняется по прежним правилам. Поздний snapshot/replay с прежним user_id
не вставляется заново, даже при отключённых SQLite FK. Данные другого пользователя сохраняются.
Ранее осиротевшие исторические строки с неизвестным owner не связываются с аккаунтом догадками;
исторические backup/external logs и расширенный retention этим этапом не очищаются.

### Проверки и ограничения

Данные синтетические: временный SQLite, mock AI, local storage и disposable PostgreSQL schemas проекта
velorian-log23. Рабочие .env/БД/backend/data, S3, frontend и реальные AI-провайдеры не использовались.

- Расширенная профильная матрица: **629 passed / 32.28s**; включает API/OpenAPI, auth/profile/admin,
  User/Security Activity, contracts/writers/context, GenerationRun/Stop/reconnect/idempotency,
  Memory/Projects и AI usage/budget/recovery. Это не полный backend-прогон.
- После уточнения счётчиков потерь и KEY SHARE: **86 passed, 1 skipped / 5.71s**. Единственный skip —
  проверка PostgreSQL locks, отдельно выполненная на реальном PostgreSQL.
- Финальный адресный storage-прогон: **21 passed / 3.78s**; 19 реально используют PostgreSQL,
  два прежних endpoint/origin-теста — изолированный SQLite. Наборы пересекаются и не суммируются.

Проверены все новые виды действий, legacy/current approach API, actor/subject/scope/privacy,
отсутствие событий на чтении/no-op/rollback/чужом ресурсе, повтор X-Request-ID и reconnect, Stop,
queue overflow/SQL failure без отказа бизнес-операций, Security Audit и AI Usage, UTC/correlation,
конкурентный replay/collision, transient retry/unknown commit metrics, purge/rollback/late delivery.
Реальный PostgreSQL подтвердил, что Activity lock допускает изменение роли, но не удаление User до
завершения доставки. Новые функциональные пропуски и дефекты guard/метрик предварительно воспроизведены
падающими тестами. Применены skill-router, Software Architecture, TDD, Verification Before Completion.

Выявлено существующее ограничение KB: «сохранить rated response → создать Markdown attachment → снова
сохранить rated response» конфликтует с UNIQUE(user_id,source_message_id). Схема/бизнес-логика не менялись;
test_rejected_rated_knowledge_bundle_does_not_log_success подтверждает отсутствие ложного события после
этого rollback. Исправление сценария требует отдельной задачи. Политика Activity остаётся best effort,
retention/историческое обезличивание не расширены. LOG.3.1 и последующие этапы не начаты.

## LOG.3.1 — Context Builder, Memory и RAG

Исходная ревизия `f77dc4925676571cb4289e2c81293991e2f45025`. Новая диагностика — best-effort
agent milestones в существующем registry v1 и JSONL writer. Новых таблиц, миграций, SQL writers,
зависимостей, публичных API и инфраструктуры нет. Activity, Security Audit, AI Usage и ledger не меняют
назначения/гарантий. LOG.3.2, TTFT и подробная телеметрия провайдеров не реализованы.

### События и точки регистрации

| События | Где / подтверждённый смысл |
| --- | --- |
| CONTEXT_BUILD_STARTED / CONTEXT_BUILD_FINISHED | build_chat_context: вход, длительность и результат реального построения; full attempt |
| CONTEXT_PROTECTED_FACTS | _branch_summary_context_text: результат уже выполняемого parsing registry, количества entities/identifiers/measurement groups; не содержимое |
| CONTEXT_COMPACT_RETRY | Worker только после существующего решения действительно начать compact retry без частичной выдачи; before/after/excluded message counts, attempt=compact |
| MEMORY_RETRIEVAL_STARTED / MEMORY_RETRIEVAL_FINISHED | retrieve_relevant_memory: scoped SQL, safety filtering, preference override, ranking, встреченная дедупликация и выбор |
| MEMORY_JOB_QUEUED | После принятия в существующую очередь; queue_depth, не обещание dispatch или завершения |
| MEMORY_EXTRACTION_STARTED / MEMORY_EXTRACTION_FINISHED | _extract_and_store_memory: жизненный цикл операции, включая eligibility/claim/skip, extraction attempt, validation и persistence |
| MEMORY_EXTRACTION_SKIPPED | claim_memory_extraction после commit: duplicate receipt, legacy_history_unknown или provider_unavailable |
| MEMORY_PATCH_VALIDATED | validate_memory_patch: длительность, результат valid/empty/invalid, предложенные/выбранные/исключённые количества |
| MEMORY_PATCH_SAVED | Только после успешного commit всей patch вместе с receipt; агрегаты фактически наблюдавшихся writes/freshness/dedup/ambiguity |
| RAG_RETRIEVAL_STARTED / RAG_RETRIEVAL_FINISHED | KnowledgeRetrievalService search/list и реальный document-chunk lookup; source=knowledge/documents, mode, длительность, bounded counts/reason |
| KNOWLEDGE_RETRIEVAL / KNOWLEDGE_RETRIEVAL_EMPTY | Прежний log_knowledge_retrieval: безопасная проекция результата и включения в контекст, без query/title/filter values/hash |

Прежние MEMORY_JOB_SKIPPED/CANCELLED/FAILED и BRANCH_SUMMARY_METRICS сохранены. Для первого добавлены
только not_extractable/duplicate к существующим shutdown/queue_full. Порядок MemoryJob, per-user gate,
durable claim до AI и запрет повторного dispatch не менялись. Прежние расширенные summary debug metrics
остаются под своими development flags; production получает summary_count/estimated_summary_tokens и
агрегат protected-facts из реального Context Builder, без нового анализа текста.

### Metadata и точность измерений

Разрешены только общая конечная схема агрегатов COUNT/DURATION и enums attempt/source/mode/reason/result.
Неизвестные имена, строки, отрицательные/нечисловые значения и превышения лимитов отвергаются контрактом.
Новых labels с user/run/project/query нет; TECHNICAL_EVENTS использует уже существующие event/level.

Context Builder передаёт уже вычисленные estimated_system/summary/history/memory/document/knowledge/user/input_tokens,
context_budget/max_input_budget/history_budget/effective_history_budget, summary_count/memory_count,
context_attached_count/document_truncated_count и eligible history candidate/selected/excluded counts.
Токены **оценочные**, не actual provider usage. Категории document и knowledge разделяют прежний
knowledge_tokens aggregate; сумма категорий равна прежнему total_tokens. Дополнительной токенизации нет.
History counts относятся к подходящей истории после проверки ветки и summary coverage, без current message;
они не являются размером всей таблицы messages. Причины сокращения: history_budget/context_budget/input_budget.

Memory candidate_count — строки после существующего owner/scope SQL, а не количество всех пользовательских
фактов. filtered_count отражает safety filter, overridden_count — применённый project preference override;
ranked_count — положительно оценённые записи. deduplicated_count считает дубли, встретившиеся до остановки
по limit, не делает дополнительного полного прохода. global/project/unassigned_count относятся к выбранным
результатам. reason=limit означает достижение границы, не доказательство дополнительных релевантных записей.

В validation считаются элементы исходных допустимых containers и итоговой нормализованной patch.
extraction_attempt_count означает вход в существующую функцию extraction, **не доказательство отправки
платного запроса**. Провайдерная ошибка и invalid result могут возвращать одинаковое None: такой исход
помечается extraction_failed_or_invalid, без ложного утверждения о выполненной validation. Операция со
skipped result не становится выполненным AI-вызовом из-за события STARTED.

applied_count/stale_count собираются по результату прежнего SQL, без изменения UPSERT/freshness condition
или дополнительных запросов. PostgreSQL driver может вернуть неизвестный rowcount: тогда используется
уже читаемая provenance для доказанного несовпадения source (отклонённый более старый/equal источник),
а неоднозначные writes считаются unknown_write_count. Неизвестный applied_count не заменяется нулём;
он исключается из metadata. Неподтверждённый commit не публикует PATCH_SAVED; error/cancelled FINISHED
не объявляет tentative applied_count подтверждённым. Receipt/patch остаются операционным источником истины.

RAG counts относятся к уже ограниченной SQL/ранжированной выборке. Для list не вычисляется неизвестное
число результатов за SQL LIMIT. Причины остаются существующими конечными кодами (нет active items,
approach/filter mismatch, no_textual_overlap, matched/listed и т.д.). Document retrieval также отмечает
empty_query/no_candidates/no_overlap с сохранением прежнего fallback. Пустой attachment_ids не запускает
поиск и не создаёт RAG pair. Project Context по-прежнему не вызывает общую KB/KnowledgeApproach;
поиск подтверждённых документов самого диалога остаётся допустимым. Никакого поиска ради диагностики нет.

### Корреляция, доставка и ошибки

core/agent_diagnostics снимает существующие event links LOG.1.1, строит/сериализует v1 и передаёт запись
существующему velorian.observability/SnapshotQueueHandler. Общая схема проверяется повторно перед JSONL IO.
Блокирующего физического IO в новых producers нет. ContextVar хранит только агрегаты текущего этапа;
вложенные этапы и параллельные операции изолированы. Локальный span наследует подтверждённый parent и
имеет свою последовательность, не реконструирует её по timestamp и не является глобальной timeline.
MemoryJob сохраняет свой исходный diagnostic_context при queue/pump/thread/async boundaries; чужой job
его не заменяет. run/project/user связываются только существующим подтверждённым контекстом.
Standalone/исторические вызовы без origin имеют NULL links в v1, а не выдуманный request/run задним числом.

duration_ms — monotonic длительность этапа, включая дочернюю обработку и enqueue начала, без ожидания
физического flush; это не TTFT и не provider latency. Контекст/Memory/RAG errors сохраняют исходное
исключение или отмену. В event попадает только allowlisted AppError code, иначе INTERNAL_ERROR; даже
ошибка чтения свойства code не заменяет исходное исключение. Отказ sink/metrics или переполнение queue
не меняет бизнес-результат; ёмкости, bounded batch/flush/shutdown и метрики потерь LOG.1.2 сохранены.
Доставка best effort, без exactly-once/durable spool. Новых задач, AI-вызовов или SQL-запросов нет.

Metadata не содержит prompt/message/context, summary/protected facts, Memory facts, KB/query/embeddings,
названия документов/файлов, headers/credentials или raw exceptions. Удалён прежний query/results/title/
metadataFilters/queryHash из KB log во всех окружениях, включая development. Лимиты 4 KiB metadata и
8 KiB полного envelope сохраняются; события не создаются на каждый токен, chunk или элемент Memory.
Обезличивание внешнего JSONL/backup и расширенный retention не добавлены.

### Проверки

Синтетические данные, mock AI, временный SQLite и отдельные PostgreSQL schemas в Compose-проекте
velorian-log31. S3/frontend/full backend/deployment не запускались, рабочие dotenv/БД не использовались.

- Расширенная профильная матрица: **740 passed / 30.54s**, включая Context/Memory/RAG, API/OpenAPI,
  scoped Memory/provenance/validation/concurrency/durable receipts, GenerationRun/Stop/reconnect/compact,
  Security Audit, Projects, User Activity, writers/contracts и AI budgets/accounting.
- После уточнения safe error access, причин None result и PostgreSQL known/unknown counts:
  **491 passed / 9.98s** в адресной матрице изменённых компонентов и прямых зависимостей.
- **2 passed / 0.80s** на реальном изолированном PostgreSQL: unassigned/project scope, receipt dedup,
  свежий/устаревший patch, known/unknown diagnostics при неизменном SQL и сохранении новых данных.
  Наборы пересекаются; их количества не суммируются.

Первичный широкий прогон: 737 passed / 1 failed — test_bootstrap_and_cli_creation_roll_back_on_audit_failure
из-за owner, оставленного общими API-тестами. Повтор выполнен с прежним порядком Security Audit до API;
тест и бизнес-логика не ослаблялись/не менялись, окончательная матрица выше прошла. Первичный PG-прогон
выявил неизвестный driver rowcount; окончательная диагностика сохраняет unknown и подтверждённую freshness.
Docker daemon первоначально был остановлен; использован установленный Docker Desktop, новых зависимостей нет.

Проверены успешное построение/сокращение/summary/protected facts, scoped retrieval/ranking/dedup,
validation/commit/freshness/duplicate receipt, background и параллельная корреляция, cancellation/rollback,
реальный RAG и его отсутствие для общей KB в project context, privacy, compact без лишних вызовов,
overflow/ошибка sink без изменения основного результата и сохранение исходного исключения.
Новые пропуски/ошибки предварительно воспроизведены падающими регрессиями; старые тесты не ослаблены.
Применены skill-router, Software Architecture, TDD и Verification Before Completion.
Ограничения: best-effort JSONL, NULL неподтверждённых links/чисел, прежний debug-only summary trace,
неизменённый известный дефект rated-response KB из LOG.2.3. LOG.3.2 не начат.

## LOG.3.2 — AI-вызовы, TTFT и GenerationRun

Диагностика добавлена в существующие streaming Groq/Gemini и общий paid completion
(Groq title, branch summary, memory extraction, vision). Retry/edit используют прежний
chat worker; compact и самостоятельные вспомогательные попытки сохраняют разные usage_event_id.
Схема БД, алгоритмы резервирования/settlement, AIUsageEvent, публичный API и NDJSON не менялись.

### События и границы подтверждения

Все новые события проходят registry/v1 и прежний bounded JSONL writer. Прежние
AI_FINAL_CONTEXT, AI_PROVIDER_ATTEMPT_FINISHED, AI_USAGE, CONTEXT_COMPACT_RETRY,
GENERATION_STARTED/COMPLETED/FAILED/STOPPED/INTERRUPTED и subscriber/reconnect events сохранены.

| Событие | Наблюдаемый факт |
| --- | --- |
| GENERATION_ADMISSION | Результат существующей проверки глобального/per-user слота; granted/denied |
| GENERATION_STATE_CHANGED | Уже закоммиченный переход queued/running/completed/stopped/failed/interrupted, previous_status, recovery |
| AI_ADMISSION_DECISION | Завершение прежнего budget begin: granted/denied/error/cancelled, admission_ms, известный резерв |
| AI_CALL_STARTED | Вход в SDK после успешного допуска; это ещё не доказательство отправки |
| AI_PROVIDER_INTERACTION_CONFIRMED | Первое наблюдение внешнего взаимодействия: http_response, sdk_chunk, sdk_result или error_response |
| AI_FIRST_CONTENT | Первый непустой после strip decoded content фрагмент конкретной попытки, один раз |
| AI_PROVIDER_ATTEMPT_FINISHED | Provider outcome, разрешённый finish reason/error code, usage и отдельные monotonic длительности |
| AI_USAGE_RECORDED | После успешного commit канонического AIUsageEvent; повторная запись не создаёт повторную проекцию |
| AI_BUDGET_FINALIZATION | Завершение прежнего ledger.finalize: запрошенная стоимость и подтверждение/неподтверждение возврата из commit |
| AI_BUDGET_RESERVATION_EXCEEDED | Прежний ledger event теперь сохраняет полные actual_units/reserved_units и подтверждённый usage_event_id |

dispatch_state=not_started/unconfirmed/confirmed описывает только наблюдение. Успешный резерв
и ledger dispatch intent не доказывают отправку. Groq подтверждается наличием HTTPX response
либо SDK chunk; Gemini — первым chunk (создание async iterator может быть ленивым).
Для non-stream completion подтверждением служит возвращённый SDK result. Структурированное
SDK error.response также подтверждает взаимодействие. Точного времени отправки пакета здесь нет;
вход в SDK может включать прежние SDK internal retries. Их настройки не менялись.
При бюджетном отказе или AI-off provider STARTED/FINISHED не создаются. Отмена допуска
не объявляется policy denial и не утверждает отсутствие уже удержанного резерва.

### Временные показатели

| Поле | Начало → конец, по monotonic clock |
| --- | --- |
| CONTEXT_* duration_ms | Прежняя длительность Context Builder; отдельно от SDK и TTFT |
| GENERATION_ADMISSION admission_ms | Только синхронная проверка слотов; без ожидания request locks/контекста |
| AI_* admission_ms | Вход → возврат/ошибка прежнего budget begin, включая ожидание ledger thread |
| ttft_ms | Непосредственно перед SDK create → первый decoded непустой/непробельный content до yield |
| provider_elapsed_ms | Вход в SDK → терминальное завершение чтения/SDK, до явного owned cleanup и settlement |
| call_elapsed_ms | Вход в SDK → финальное диагностическое наблюдение после cleanup и budget finish; без последующей записи AIUsageEvent |
| run_elapsed_ms | Локально наблюдённый commit создания GenerationRun → commit перехода; терминальный переход заканчивает измерение |

TTFT — время до первого содержательного фрагмента, не точное время первого model token
или network byte. Служебные, usage-only, пустые и whitespace chunks не запускают TTFT;
выдача пользователю прежняя, включая whitespace. Non-stream completion не даёт TTFT.
Ошибка/Stop/timeout до content сохраняют unknown. Unknown представлен NULL либо отсутствующим
полем в прежнем legacy→v1 адаптере, никогда искусственным нулём. Старый latency_ms
AIUsageEvent/analytics сохранён с прежними границами, включая admission.
Встроенный в SDK/HTTPX EOF-close может уже входить в provider_elapsed_ms;
отдельное время network/model compute из этого показателя не выводится.

Generation clocks ограничены 1024 локальными запусками; терминальные записи удаляются.
После restart, orphan recovery, отсутствующего creation clock или eviction run_elapsed_ms
неизвестен. Wall-clock timestamps не используются для восстановления duration; прежний
GENERATION_INTERRUPTED теперь также не выдаёт вычисленный из UTC latency_ms.
Reconnect/отключение HTTP subscriber не завершают GenerationRun и не создают новую попытку/TTFT.
Stop и timeout используют прежнюю owned cleanup: слот удерживается до закрытия response.

### Корреляция, финансы и защита данных

LOG.1.1/LOG.2.1 scope сохраняет correlation_id/request_id/user/run и отдельный usage_event_id
конкретной попытки. Main/full, compact и standalone completion не смешиваются. Summary retry-N
нормализуется для диагностики в initial/retry + retry_index; финансовый ключ/attempt не меняется.
Lifecycle использует только подтверждённые ORM run/user/conversation и persisted diagnostic root;
чужой текущий scope очищается. У вспомогательного вызова до создания run или без origin
generation_run_id/request_id остаются неизвестными; связи задним числом не изобретаются.

AIUsageEvent остаётся источником записанного usage/стоимости, ledger — бюджета. Это проекции,
не дополнительные финансовые receipts. Оценочные context tokens отделены от provider usage;
status=success у AI_USAGE_RECORDED означает успешную запись receipt, а не успешную генерацию;
исходный outcome сохраняется в AIUsageEvent и AI_PROVIDER_ATTEMPT_FINISHED.
usage_state=known/partial/unknown, cost_state=known/unknown. Денежные metadata — точные целые
units по 10^-8 USD, полученные прежним money_units из существующей стоимости. Unknown cost
не становится нулём; консервативный резерв остаётся у ledger. Превышение записывается полностью.
AI_BUDGET_FINALIZATION отражает аргумент finalize и commit_ack, **не подтверждает новое списание
или текущее состояние receipt при идемпотентном повторе**. Отмена ожидания commit даёт
unconfirmed даже если поток мог завершить commit; сверка остаётся задачей ledger.

Новых SQL-запросов, таблиц, финансовых writes, фоновых задач и зависимостей ради диагностики нет.
На попытку ограниченное число milestones, без события на delta. Используются прежние
TECHNICAL_EVENTS и bounded writer/drop/flush/shutdown метрики, без новых высококардинальных labels.
Ошибка/overflow writer не меняют SDK результат, исходное исключение, отмену или response cleanup.
Delivery best effort; benchmark влияния на production latency этим этапом не выполнялся.

Новые metadata строго allowlisted: без prompts, AI replies, сообщений, Memory/RAG content,
сырых SDK objects, headers, credentials и raw exception text. Сохраняются лимиты 4 KiB/8 KiB.
Прежние development-only Groq/summary debug flags не расширялись.
Timeline API, UI, export, расширенный retention и LOG.4 не реализованы;
известный несвязанный KB-дефект остаётся вне объёма этапа.

### Проверки LOG.3.2

Исходный HEAD: `9bd41a15ae97c283820a4929432122c71bf06c92`, ветка feat/logging-observability.
Синтетические данные, изолированный SQLite из test fixture, mock Groq/Gemini и установленный
Groq SDK с локальным HTTPX transport; реальные AI-вызовы, dotenv, рабочая БД и backend/data не использовались.

- Расширенная профильная матрица: **644 passed / 30.53s**, без предупреждений. Покрыты AI,
  GenerationRun/Stop/timeouts/reconnect/persistence, budgets/analytics, корреляция/registry/writers,
  Context/Memory/summary, Projects, Security Audit, API/OpenAPI.
- После переиспользования существующего safe provider error classifier и дополнительной проверки
  границ owned cleanup: **409 passed / 10.47s**, без предупреждений. Это адресный повтор
  затронутых компонентов и прямых зависимостей; наборы пересекаются и не суммируются.
- Финальная проверка выявила возможность смешать persisted root восстановления с request_id
  другого запроса того же пользователя. После воспроизведения новой регрессией scope ограничен
  совпадающим root; при recovery без origin текущий request не заимствуется. Адресная матрица
  GenerationRun/корреляции/Stop/reconnect/Projects/Activity: **100 passed / 7.11s**, без предупреждений.
  Остальной исполняемый код после набора 409 не менялся; эти наборы также пересекаются.

Новые регрессии проверяют deterministic TTFT Groq/Gemini (service/whitespace → content), неизвестный
TTFT при non-stream/error/timeout/Stop до content, отдельные compact usage/TTFT, параллельную
user/root изоляцию, admission cancellation/AI-off без dispatch, reconnect без нового AI,
committed lifecycle/orphan unknown duration, канонический usage replay, неизвестную стоимость,
полный reserve overrun и консервативную unknown finalization. Локальный SDK проверяет закрытие
response при отмене до/после content, first-chunk timeout, writer exception/overflow и ошибке
обработки chunk. Управляемый clock подтверждает: provider interval 3s, call interval с cleanup 10s.
Исходные test_release_provider_cleanup.py (H1) и test_groq_stream_cleanup.py не изменены и прошли.

git diff --check пройден. Миграций и изменений SQL нет, поэтому новый PostgreSQL-прогон не требовался;
Docker/S3/frontend/full backend/deployment не запускались. Новые пропуски предварительно
воспроизведены падающими тестами, старые проверки не ослаблялись.
Применены skill-router, Software Architecture, TDD и Verification Before Completion.
Ограничения доставки и unknown-показателей описаны выше; этап готов к LOG.4, который не начат.

## LOG.4 — Generation Timeline

Исходный HEAD `a96c7ab8f05ae7714e2528d4c100b8c3a04f5815`, ветка `feat/logging-observability`.
Добавлен диагностический read model над существующими источниками, без новых таблиц, миграций,
долговременного индекса, writers, бизнес-событий и зависимостей. Алгоритмы генерации, Context Builder,
Memory/RAG, бюджетный ledger, AI Usage и гарантии записи не меняются. LOG.5.1 не реализован.

### Источники и стоимость чтения

| Источник | Наблюдаемый факт / ограничения |
| --- | --- |
| GenerationRun | Текущая SQL-проекция статуса, времён и persisted origin. Это не реконструированные переходы состояний |
| ActivityEvent | Только v1 diagnostic_envelope с совпадающими SQL id/user/type/status/time/root/request/run/schema; legacy resource поля не возвращаются |
| AIUsageEvent | Канонический receipt с существующими UUID, recorded usage, nullable diagnostic links и временем SQL-записи; не дополнительный вызов AI |
| JSONL | Валидные v1 или вложенный diagnostic v1: HTTP, creation/state, Context/Summary/protected facts, Memory/RAG, admission, SDK/TTFT/stream/compact, Stop/reconnect, budget/usage milestones |

Run возвращается отдельной структурой. Из его created_at/started_at/finished_at не генерируются события
GENERATION_STATE_CHANGED и не вычисляются длительности. Если стадии отсутствуют в источниках, пустоты
не заполняются. TTFT/durations возвращаются только как фактически записанные поля envelope/metadata.
SQL AI Usage сохраняет старую семантику latency_ms; из неё не выводится TTFT.

SQL использует существующие индексы LOG.2.1: прямой generation_run_id и diagnostic_correlation_id,
каждый отдельной ORDER BY(created_at,id) LIMIT 257 веткой, без OR/COUNT/N+1. Возвращаются максимум
256 строк каждой ветки (до 1024 прочитанных строк на два источника, плюс bounded probes).
Дополнительно — PK lookup Run и LIMIT 2 probe уникальности root: не более шести SELECT самого reader
при известном root. Авторизация использует прежние dependencies отдельно. Envelope ограничивается
в SQL substr(...,1,8193), затем повторно проверяется полный UTF-8/v1 контракт.

JSONL reader читает только settings.observability_log_path и числовые архивы .1–.5, максимум **6 файлов**,
по **128 KiB хвоста**: до **768 KiB** на запрос, **4096 строк**, **1024** подходящих файловых событий.
Никакого полного сканирования журналов при API-запросе нет. Ограничения фиксированы сервером.
Используются O_NOFOLLOW/O_NONBLOCK, fstat regular-file check и ограниченный pread; symlink/device/FIFO
не становятся источником данных. Начальный обрезанный фрагмент и незавершённая последняя строка не
интерпретируются как событие. Ошибки UTF-8/JSON/schema/размера, rename races и недоступные файлы учитываются
без raw content/path/error в ответе. Descriptor закрывается в том же запросе.

Endpoint — существующий FastAPI sync worker path: SQL и file IO не выполняются в event loop.
Чтение имеет ограниченные row/byte/line/response buffers; новый background service или глобальный cache
не создаётся. Старые события вне хвостов могут оставаться в физических файлах, но в этот bounded view
не попадают: это явно read_limit, а не утверждение их удаления. Для полного исторического произвольного
поиска позже потребуется отдельно согласованный долговременный event index; LOG.4 его не создаёт.

### API и доступ

`GET /api/admin/generation-runs/{run_id}/timeline?pageSize=50&cursor=...`

- run_id — UUID; pageSize 1–100, default 50; cursor — opaque string до 1024 символов.
- ADMIN и OWNER используют существующий require_admin и могут читать безопасную диагностику указанного
  run. USER получает 403, anonymous — 401. Принадлежность берётся из GenerationRun.user_id в SQL, не из
  client correlation/header/cursor. Совпадение диагностических ID не даёт прав.
- Несуществующий Run — 404 GENERATION_NOT_FOUND. Невозможность проверить Run/source of truth —
  503 TIMELINE_UNAVAILABLE; чтение JSONL не обходит этот контроль.
- Ошибка отдельного Activity/AI Usage/JSONL источника даёт доступную частичную историю с state источника.
- Некорректный cursor — 422 TIMELINE_CURSOR_INVALID; изменившийся view — 409 TIMELINE_CHANGED.
- Ответ имеет Cache-Control: no-store и Pragma: no-cache. Клиентского пути к журналу, export и UI нет.

Ответ TimelineResponse типизирован в timeline_models.py:

| Поле | Контракт для LOG.5.1 |
| --- | --- |
| run | Текущие безопасные поля SQL snapshot; UUID владельца/диалога, persisted origin, статус/времена, проверенные provider/model/code. Нет idempotency key, legacy header, текста сообщений |
| entries | До pageSize записей: id, kind, sources, link, event v1, ordering_evidence |
| kind=event | Реальный сохранённый диагностический envelope; id=`event:<event_id>` |
| kind=usage_receipt | Явная v1-проекция существующего AIUsageEvent; id=`usage:<receipt_id>`, event_id и usage_event_id берутся из его реального PK, новых UUID/событий не создаётся |
| sources | activity/ai_usage/jsonl; available/partial/missing/unavailable, truncated, bounded read/invalid/legacy counters. Это стоимость чтения источника, не число стадий генерации |
| completeness | unknown/partial, reason codes и confirmed_event_loss=null, если потери для данного run не доказаны |
| snapshot_at, view_id | UTC cutoff для событий / идентификатор именно этого авторизованного набора фактов и текущей Run-проекции |
| next_cursor, has_more | Следующая страница **в пределах удержанного view**, не обещание чтения всей истории вне лимитов |
| causal_order | false при противоречивом parent cycle; fallback порядок детерминирован, но не объявляется причинным |

У receipt нет выдуманных parent/sequence/instance, recorded_at остаётся null. Вызовы до создания run
сохраняют generation_run_id=null и link=operation_root. Metadata receipt повторно проходит AI_USAGE
allowlist: неизвестная модель/строка не выдаётся; неизвестные токены не заменяются нулём. Цена и бюджетные
суммы не агрегируются, источник финансовой истины не меняется. UI должен группировать по usage_event_id,
не считать receipt и диагностическую проекцию дополнительными AI-попытками.

### Доказательство связей

Прямая связь требует generation_run_id этого Run, совпадающий user_id, непротиворечивые conversation_id
и известный persisted root. Явное указание другого run/user/root исключает запись даже при совпадающем
request/usage/parent ID. Эти вторичные поля сами по себе не расширяют набор событий.

Root-only связь требует persisted диагностический root, ровно один существующий Run с этим root
(probe без user-фильтра обнаруживает и межпользовательскую коллизию), совпадающего владельца и допустимого
conversation. При известном origin_request_id требуется его совпадение; известные instance IDs не должны
противоречить origin. Для ещё не привязанного user_id=null дополнительно обязательна полная совпадающая
origin request/instance tuple. При неоднозначном root root-only события исключаются.
Legacy correlation_id и сходство timestamps/model/content не используются. Исторический NULL origin не
заполняется при чтении: допустимы только доказанные прямые run-связи, остальные стадии неизвестны.
Security Audit/category=security не выдаётся через Timeline, включая OWNER; его права/канонический store
не расширяются этим API. Actor и subject остаются отдельными v1-полями, не становятся владельцем run.

### Дедупликация, порядок и пагинация

Одинаковые валидные envelopes с одним event_id объединяются, sources сохраняет оба подтверждения.
Противоречащий файл не перезаписывает SQL Activity. У двух противоречащих файловых копий без канонической
SQL-копии нет победителя: обе исключаются с event_conflict независимо от физического порядка.

Явные parent_event_id задают topological order и имеют приоритет над clock skew. Между независимыми
узлами — UTC created_at, instance/request/usage IDs и стабильный entry id; физический SQL/file порядок
не доказательство причинности. Отсутствующий parent не ищется по всему диску/чужим scope.
ordering_evidence=local_sequence добавляется только к parent-linked паре с теми же подтверждёнными
instance/request/run/usage и sequence+1. Иначе sequence возвращается как локальное наблюдение и не
создаёт ребра: отдельные spans могут сбрасывать его даже в одном request/instance. После restart sequence
не глобален. Цикл сохраняет безопасные факты в fallback UTC/ID порядке, сообщает parent_cycle/causal_order=false.

Максимум **1024 entries** в одном удержанном view, **512 KiB итогового ответа**, включая обе записи receipt/event,
metadata и cursor. Byte cap может уменьшить страницу относительно pageSize. После первой страницы cursor
содержит фиксированный cutoff, Run id, offset и digest авторизованного набора. Это проверка согласованности,
не credential/signature и не способ доступа. Каждая страница заново проверяет роли/Run/все связи и лимиты.
Изменение видимых событий, поздний flush, ротация с потерей выбранных фактов или изменение Run даёт 409:
LOG.5.1 должен обновить список с первой страницы. Unrelated строки не меняют digest выбранного набора.

### Полнота, privacy и границы

Ни один ответ не объявляет best-effort историю complete. unknown означает отсутствие доказательства
полноты, partial — замеченное ограничение чтения/источника/валидности/связей. reason codes:
best_effort, run_active, origin_unknown, ambiguous_root, source_unavailable, read_limit, invalid_records,
legacy_records, missing_parent, event_conflict, parent_cycle. Часть счётчиков JSONL относится ко всему
прочитанному окну, а не к потерям выбранной генерации. Ротация, лимит, legacy или missing parent не
доказывают потерю событий: глобальные drop counters writer нельзя приписать конкретному run, поэтому
confirmed_event_loss здесь остаётся null. UI обязан показывать эти ограничения и отличать их от loss=true.

Все выдаваемые поля проходят v1/per-event validation; SQL envelope сверяется с его колонками.
Нет prompts/replies/Memory/document content, произвольных URL/headers/credentials/SQL/raw exceptions,
сырых JSONL, resource_name/path и чужих событий. Исторические технические строки вне текущей server
allowlist не расширяют допустимые значения. Read API не вызывает AI, не создаёт receipt/финансовую запись,
не меняет Memory/RAG/Run и не делает writer flush. Прежняя HTTP/security диагностика чтений остаётся прежней.

### Проверки LOG.4

Новые deterministic тесты используют isolated SQLite и synthetic JSONL/tmp_path; AI не вызывается.
Наличие/роли endpoint сначала подтверждены красным тестом. Проверены: все сохранённые стадии завершённого
fixture без заявления complete, active/legacy/restart, main/compact/Stop/reconnect/Memory, root-only scope,
коллизия root, чужие user/run, receipt projection, dedup/conflict/corruption/partial append, недоступные sources,
parent/clock/sequence/cycle ordering, cursor/refresh, SQL LIMIT branches, byte/page/window/line caps, symlink
rejection и privacy. Golden OpenAPI дополнен только новым путём и шестью именованными схемами; старые
API assertions сохранены. Схема БД не менялась, PostgreSQL-specific SQL/locking/writes не добавлялись.

Финальная профильная матрица: **390 passed, 1 skipped / 11.18s**, exit 0, без предупреждений.
Skip — существующий test_postgresql_delivery_protects_identity_without_blocking_role_update:
PostgreSQL row-lock compatibility, недоступная для SQLite fixture; это не пропуск Timeline-теста.
Схема/locking/writes PostgreSQL не менялись, отдельный PG-прогон не требовался и не заявляется.

```bash
cd backend
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q --tb=short --show-capture=no \
  tests/test_admin_analytics.py tests/test_admin_users.py tests/test_security_audit.py \
  tests/test_generation_timeline.py tests/test_backend_contracts.py tests/test_event_contracts.py \
  tests/test_diagnostic_storage.py tests/test_diagnostic_context.py tests/test_observability.py \
  tests/test_generation_observability.py tests/test_ai_call_observability.py tests/test_ai_financial_diagnostics.py \
  tests/test_generation_diagnostics.py tests/test_generation_reconnect.py tests/test_independent_generations.py \
  tests/test_context_diagnostics.py tests/test_memory_diagnostics.py tests/test_memory_diagnostics_storage.py \
  tests/test_agent_diagnostics_delivery.py tests/test_user_activity_generation.py \
  tests/test_user_activity_storage.py tests/test_telemetry_writers.py
```

git diff --check пройден. Это профильная приёмка, не полный backend-прогон. Frontend/S3/deployment,
рабочая БД, пользовательский .env и реальные AI-вызовы не использовались. Блокеров LOG.4 в проверенном
объёме не выявлено. К контракту интерфейса LOG.5.1 готово, сам этап и последующие работы не начаты.
Применены skill-router, Software Architecture, TDD и Verification Before Completion.

## LOG.5.2 — безопасный экспорт диагностики GenerationRun

Исходная ревизия `da1d195d2e73fd8dbd8d1c0f2cdc990c55a72a08`, та же ветка.
По отдельному разрешению пользователя добавлена ровно одна миграция расширения `ck_security_type`.
Новых таблиц/колонок в итоговой схеме нет; AI/GenerationRun/Memory, финансовый учёт и механизм
доставки событий не изменены. LOG.6, retention/rotation/cleanup и массовый экспорт не реализованы.

### HTTP и обязательный аудит

`POST /api/admin/generation-runs/{run_id}/diagnostics/export`, без тела/настроек/путей к файлам.
Только OWNER через прежний `require_owner`; штатный CSRF middleware обязателен. ADMIN/USER — 403,
без сессии с валидным CSRF — 401; отсутствие/ошибка CSRF — 403, отсутствующий run — 404.
После bounded подготовки роль повторно проверяется под identity lock перед аудитом.

Успешный ответ: JSON attachment, постоянное имя `velorian-diagnostics.json` без UUID/PII,
`Content-Disposition: attachment`, `Cache-Control: no-store`, `Pragma: no-cache`,
`X-Content-Type-Options: nosniff`. Файл готовится в памяти, не сохраняется на сервере и не отправляется
внешним сервисам. Ошибки подготовки дают безопасный `DIAGNOSTICS_EXPORT_UNAVAILABLE` (503),
ошибки обязательного аудита/commit — прежний `SECURITY_AUDIT_UNAVAILABLE` (503), без attachment.

Registry расширен типом `security.diagnostics_export_prepared`: category=security,
guarantee=critical_audit, status=success, actor=user, destination=security_audit_store.
В envelope разрешены реальный actor_user_id, целевой generation_run_id, время и штатные
root/request/instance корреляции. Строгая metadata-схема: только `source=http`, `result=prepared`,
`resource_type=generation_run`, `export_bytes=1..524288`. Для этого типа writer допускает только
данную ресурсную ссылку; для семи прежних типов запрет generation_run_id сохранён.
Имена пользователей, содержимое файла, псевдонимы, raw payload и сообщения исключений в аудит не входят.
Ресурс хранится в envelope существующей таблицы; новая SQL-колонка не нужна.

Используются прежние `require_event`, identity locks, INSERT/replay и append-only защита.
Commit аудита выполняется **до создания attachment Response** и проверен отдельным подключением в тесте.
При потере acknowledgement commit файл не выдаётся, хотя аудит уже мог сохраниться.
Запись доказывает успешную подготовку сервером, а не получение/сохранение файла браузером.
Обычная обработка 401/403/CSRF сохраняет прежнюю семантику отказов Security Audit.

### Единственная миграция

`20261228_01_diagnostics_export_audit` допускает только два исходных состояния CHECK: ровно семь
прежних типов либо уже обновлённые восемь, с точным регистром строковых литералов.
Другие/отсутствующие CHECK отвергаются, не заменяются
расширенным разрешением. Историческая миграция LOG.2.2 не переписана.

- PostgreSQL: ACCESS EXCLUSIVE lock и один транзакционный ALTER CHECK, с проверкой существующих строк.
- SQLite: BEGIN IMMEDIATE и транзакционное пересоздание существующей таблицы с заменой ровно
  одного CHECK. Исходные столбцы, остальные CHECK, PK, строки, индексы и триггеры сохраняются.
  Промежуточная таблица исчезает при успехе/rollback; входящие FK вне согласованной схемы отклоняются.
- Повторное применение к восьми типам — no-op; migration marker не ставится при ошибке.

Применять существующим механизмом migrations в согласованном окне обслуживания: изменение CHECK
требует блокировок и проверки истории, время на больших БД здесь не измерялось.
Схема и сборка приложения должны обновляться согласованно. Откат только кода не удаляет аудит
экспорта; возврат CHECK к семи типам при наличии новых записей невозможен без отдельного решения
о сохранении аудита. Автоматический destructive downgrade не реализован.

### Формат и граница конфиденциальности

Версии `export_schema_version=1`, `event_schema_version=1`. Экспорт содержит:

- `application`: Velorian и nullable версия, если в выбранных валидированных событиях есть одна
  допустимая semver-версия из доверенной policy. Версия приложения сейчас не задана централизованно;
  неизвестная/неоднозначная версия остаётся NULL, версия frontend package за неё не выдаётся.
- `run`: безопасное состояние, nullable модель/провайдер/error_code и псевдонимы подтверждённых связей.
- `entries`: серверный порядок LOG.4, kind/sources/link/ordering_evidence и безопасная проекция v1.
  Сохранены parent links, отдельные usage_event_id попыток, локальный sequence, retry, Stop,
  Context/Memory/RAG, измеренные duration/TTFT и нормализованный finish_reason. Несуществующие
  tool-этапы не добавляются; будущий тип должен пройти review registry и export allowlist.
- `receipts`: до 100 канонических AIUsageEvent, только для наблюдаемых usage IDs выбранной страницы,
  с одновременно совпадающими run и user и временем не позже cutoff. Токены и nullable
  `estimated_cost_usd` — факты зарегистрированных квитанций, не полный ledger/счёт провайдера.
  Никакого суммирования дублей или вывода нулевого расхода из отсутствия квитанции.
- `completeness`, `sources`, `causal_order`, `truncated`, `limitations`: наблюдаемые ограничения,
  unknown/partial и nullable подтверждение потерь. Полнота и отсутствие потерь не заявляются.

Для каждого документа строится новая локальная карта `UUID → id-N`, единая для всех ID-полей
run/events/receipts. Повторный исходный ID получает тот же алиас независимо от роли поля.
Entry IDs пересобираются из kind и алиаса. Карта соответствий, исходные UUID, курсоры и view digest
не выдаются. `parent_in_export` показывает наличие предка именно в итоговом файле;
отсутствующая строка не превращает подтверждённую ссылку в выдуманное событие.

Вместо абсолютных created/started/finished/recorded/snapshot времён используются смещения в мс
от создания run, `time_basis=run_created_at`. Отрицательное смещение возможно при clock skew;
смещения не являются измерениями продолжительности. duration/TTFT берутся только из событий.
`estimated_tokens` (включая legacy AI_FINAL_CONTEXT input_tokens) отделены от `provider_usage`.
Явные NULL сохраняются; неизвестные значения не превращаются в нули.

Экспортная сериализация не копирует произвольные структуры: повторно валидирует v1 и создаёт
собственные фиксированные поля, числовой allowlist, разрешённые enum и проверенные model/provider.
Exception types/raw reasons/URLs/paths/prompts/Memory/documents/credentials в проекцию не входят.
Неизвестные вложенные metadata отвергаются вместе с записью, с `export_invalid_record` и partial.
Прочие дополнительные поля источника не рендерятся. Это **псевдонимизация, не полная анонимность**:
модель, структура связей, численные показатели и относительное время могут позволить сопоставление
с другими данными. Файл остаётся чувствительной диагностикой; автоматической внешней отправки нет.

### Лимиты и интерфейс

Ровно один `read_timeline(page_size=100)`, без обхода cursor/pages. Сохранены лимиты LOG.4:
6 файлов × 128 KiB, 4096 строк, LIMIT 257 / до 256 сохранённых строк на SQL direct/root branch; максимум 6 диагностических
SELECT Timeline плюс одна ограниченная receipt-выборка по PK/owner/run, сверх авторизации и аудита.
`receipts_scope=bounded_direct_run_attempts`; это независимые подтверждённые квитанции выбранного
bounded чтения, не полный usage run. При дальнейшей обрезке события этих попыток могут не войти в файл.

Итоговый UTF-8 JSON не более 512 KiB. При превышении удаляются целые записи с конца,
пересчитываются служебные признаки и выполняется повторная сериализация. Байты строки не обрезаются:
JSON всегда валиден. `export_size_limit` / `timeline_page_limit` переводят историю в partial;
ограничения источников и parent outside также явно сохраняются. Растущий журнал не дочитывается.

На `/admin/generations/:runId` только OWNER видит «Экспорт диагностики» и пояснение о псевдонимизации.
Используются прежние Button/loading и CSRF transport. In-flight guard блокирует повторные клики,
ошибки показываются безопасным текстом; возможен только явный повтор пользователем.
Ответы прежнего run/аккаунта/размонтированного экрана не запускают скачивание.
Object URL отзывается после запуска скачивания; браузерное имя также постоянное, не из недоверенного header.

### Приёмка LOG.5.2

- Профильный backend: **258 passed / 5.87s** (8 модулей); после уточнения очистки собственных
  synthetic receipts — **12 passed / 0.88s** адресно. Проверены OWNER/admin/user/anonymous,
  CSRF, 404, отзыв роли до/во время подготовки, псевдонимы/причинные связи, вложенные секреты,
  неизвестные значения, 512 KiB и валидная обрезка, заголовки, commit до Response и отказ без аудита.
- Финальная адресная storage-матрица: **14 passed SQLite / 1.83s**, **14 passed PostgreSQL / 3.20s**:
  пять сценариев новой миграции и девять прежних storage/append-only/replay/rollback/
  critical transaction сценарии. Старые строки, все семь типов, строгие CHECK, индексы/триггеры,
  повтор и rollback проверены. Первая PG-попытка исправила только новую историческую фикстуру:
  `to_metadata` не переносит ddl_if; ограничения обоих диалектов теперь выбираются явно.
  Финальная перепроверка выполнена после отдельной red/green регрессии сравнения литералов CHECK:
  приведение SQL-синтаксиса к нижнему регистру не должно скрывать несовместимый словарь типов.
- PostgreSQL 17 — одноразовый `velorian-log52-postgres`, существующий локальный образ,
  tmpfs, синтетические credentials, localhost:55439 и disposable схемы. Контейнер удалён после тестов.
- Frontend: **60 passed / 2.46s**, 5 профильных модулей; скачивание, busy/retry, 401/403/404/503,
  смена run/аккаунта, отсутствие кнопки у admin/user и совместимость Timeline/аналитики.
  Ожидаемые error logs негативных API-тестов есть; unhandled errors/act warnings нет.
- Адресный ESLint затронутых TS/TSX и `tsc -b` пройдены; production build через прежний
  `e2e/observability.vite.config.ts` (envDir=false, без application proxy) — exit 0.
- Браузер: **2 passed / 3.5s**, production preview и mock API, desktop/light и mobile/dark:
  реальный download с ожидаемыми именем/JSON, CSRF, ручной retry после 503, без page errors/
  неожиданных API. Использован установленный проектный Playwright, зависимости не устанавливались.
- `git diff --check` пройден; перед единственным коммитом этапа проверен staged-состав: только
  реализация LOG.5.2, одна разрешённая миграция, профильные тесты и эта документация.

Воспроизведение профильных проверок:

```bash
# backend (SQLite API и storage)
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q --tb=short --show-capture=no \
  tests/test_security_audit.py tests/test_security_audit_storage.py tests/test_diagnostics_export.py \
  tests/test_export_audit_migration.py tests/test_generation_timeline.py tests/test_backend_contracts.py \
  tests/test_event_contracts.py tests/test_admin_observability.py
# только disposable PostgreSQL на localhost:55439, не DATABASE_URL приложения
PYTHON_DOTENV_DISABLED=1 LOG21_TEST_PG=1 .venv/bin/python -m pytest -q \
  tests/test_export_audit_migration.py tests/test_security_audit_storage.py

# frontend
npm test -- src/components/Analytics/OwnerDiagnosticsExport.test.tsx src/api/diagnosticsExportApi.test.ts \
  src/pages/AdminObservability.test.tsx src/api/adminApi.test.ts src/pages/AdminAnalyticsPages.test.tsx
npm run build -- --config e2e/observability.vite.config.ts
./node_modules/.bin/playwright test --config playwright.export.config.ts
```

Полные frontend/backend регрессы, S3 и нагрузочные проверки не запускались. Рабочие БД/журналы,
backend/data, пользовательские данные и реальные AI не использовались. Гарантия доставки файла,
полная анонимность, полный архив и неизвестные метрики не заявляются. В проверенном объёме блокеров
LOG.5.2 нет; готово к LOG.6, сам этап не начат.
Применены skill-router, Software Architecture, TDD, Webapp Testing и Verification Before Completion.

## LOG.6 — retention, ротация и мониторинг места

Исходный HEAD `33e1dc077b72efc3dca0340612a4e329cab1d50e`, feat/logging-observability.
Сохранены один backend worker, bounded SQL/JSONL writers, registry v1, Timeline и OWNER-only экспорт.
Новых таблиц, миграций, зависимостей, сервисов и публичных API нет.

### Политика и настройки

Все имена ниже имеют префикс `OBSERVABILITY_`; переменные передаются через существующий Compose.
Обновлены только backend/.env.example, .env.production.example и шаблон docker-compose.yml.
Рабочие dotenv/БД/журналы не читались и не очищались.

| Суффикс настройки | По умолчанию / смысл |
| --- | --- |
| USER_RETENTION_DAYS | 90; известные user-типы ActivityEvent |
| AGENT_RETENTION_DAYS | 30; известные agent-типы в ActivityEvent, если такие строки существуют |
| SECURITY_RETENTION_DAYS | 180; SecurityAuditEvent, включая export-prepared audit |
| JSONL_RETENTION_DAYS | 14; общий диагностический поток, включая его agent-события |
| ERROR_RETENTION_DAYS | 30, резерв политики; отдельного error-файла нет, Uvicorn пишет в stdout |
| AI_USAGE_RETENTION_DAYS | 365, резерв политики; автоматическое удаление AIUsageEvent **отложено** |
| CLEANUP_BATCH_SIZE / CLEANUP_MAX_BATCHES | 100 строк / 6 batches на категорию за цикл |
| MAINTENANCE_INTERVAL_SECONDS | 300; между SQL-циклами и между idle JSONL ticks |
| LOG_MAX_BYTES / LOG_BACKUP_COUNT | 52428800 (50 MiB) / 40 завершённых архивов |
| LOG_ROTATION_SECONDS | 86400; смена UTC-интервала либо достижение размера |
| LOG_QUOTA_BYTES | 2147483648 (2 GiB), общая мягкая квота принадлежащих приложению JSONL-файлов |
| LOG_WARNING_FRACTION / LOG_CRITICAL_FRACTION | 0.75 / 0.90 |
| FILE_MAINTENANCE_OPERATIONS | 32 удаления/сжатия за один файловый проход; до четырёх сжатий |
| COMPRESSION_TIMEOUT_SECONDS | 5 на архив; проверяется между блоками 64 KiB |

При старте валидируются положительные целые дни/размеры, batch ≤1000, число batches ≤100,
архивов ≤512, файловых операций ≤512, конечные интервалы (1..86400 s для цикла,
1..31536000 s для ротации, 0.01..30 s для сжатия), 0<warning<critical≤1 и quota≥active cap.
Дни ограничены 36500, active cap — 1 GiB, quota — 1 TiB. Недопустимая конфигурация не запускает cleanup.

Agent milestones сейчас преимущественно находятся в общем JSONL, а не в SQL ActivityEvent;
для них действует общий 14-дневный предел. Отдельный 30-дневный agent/error файл не создан.
Названия/содержимое неизвестных исторических SQL-событий не классифицируются догадкой и сохраняются.
Критические role receipts (включая legacy admin.role_changed) исключены из Activity retention;
RoleChangeAudit не является целью очистки. Уменьшение сроков применится при следующем цикле:
оператор должен согласовать такую потерю истории до изменения production-конфигурации.

AIUsageEvent — каноническая история usage/стоимости и источник существующей аналитики. Удаление даже
settled-строк меняло бы исторические итоги и могло лишить сверку исходного финансового свидетельства.
Поэтому нет переключателя автоматического удаления usage, а 365 дней не обещают фактическую очистку.
AIBudgetDay/Reservation, GenerationRun, MemoryExtractionRun, пользователи, сообщения, проекты,
документы и файлы не удаляются. Прежняя процедура purge/anonymization пользователей не менялась.

### SQL и lifecycle

Один фиксированный daemon-поток retention запускается после init_database в FastAPI lifecycle.
Циклы выполняются последовательно, без per-event задач и общего executor backlog. Каждая категория
имеет конечный batch budget, чтобы User Activity не вытесняла Security Audit. В текущем registry
до 18 коротких транзакций / 1800 удалений за цикл по умолчанию; пустая категория заканчивается раньше.
Cutoff = aware UTC now − N дней; удаляется строго created_at < cutoff, граница сохраняется.
Используются прежние created/type-created индексы, без OFFSET и полного чтения envelopes.
PostgreSQL SELECT FOR UPDATE SKIP LOCKED и DELETE выполняются в одной транзакции:
statement_timeout=2000ms, lock_timeout=250ms, соединение освобождается после batch.
Ошибка откатывает текущий batch; ранее подтверждённые batches остаются удалёнными.
Следующий цикл повторяем и безопасен после restart. SQLite использует тот же ограниченный DELETE.

SQL retention — явно разрешённый внутренний Core-DELETE старого SecurityAuditEvent, не новый
публичный способ менять аудит. ORM append-only guards, обязательный аудит бизнес-транзакций и
неизменяемый RoleChangeAudit сохранены. Старые security envelopes больше не являются бессрочными.

Shutdown выставляет stop, не запускает следующий SQL batch/цикл и асинхронно ждёт ограниченное время.
Зависший драйвер/OS syscall нельзя принудительно остановить безопасно: единственный владелец остаётся
до завершения, счётчик lifecycle ошибок растёт, второй поток не создаётся. При таком редком отказе
нужны проверка backend/БД/host и контролируемый перезапуск, а не параллельный cleanup вручную.

### Файлы, сжатие и квота

JsonlFile остаётся физическим ресурсом существующего bounded JSONL writer. Тот же поток выполняет
append, time/size rotation, gzip, expiry и quota cleanup, в том числе при отсутствии новых событий.
Новый архив: `<active>.r-<20 цифр UTC ns>-<UUID hex>`, после сжатия `.gz`.
Старые числовые `.1`..`.999` и `.gz` также распознаются. Другие имена/подкаталоги не обходятся.
Сканирование ограничено 4096 directory entries; неполный inventory считается ошибкой, а не доказательством места.

Сначала закрытый активный файл переименовывается, создаётся новый active, затем выполняется
bounded обслуживание: удаление истёкших архивов/одного stale compression temp, ограничение числа
архивов и квоты, сжатие с консервативным scratch headroom. Gzip публикуется atomic rename только
после flush/fsync; исходник удаляется после публикации. Его mtime сохраняется, сжатие не продлевает TTL.
Ошибка/отмена оставляет исходник и удаляет незавершённый temp. Единственное временное имя
`<active>.compress.tmp` не накапливается и не является источником Timeline.
После аварии между gzip publication и unlink могут остаться обе копии: они не перезаписываются,
не объявляются подтверждённо одинаковыми и не блокируют новые записи; обычные TTL/quota удалят их позднее.
Oversized legacy-архивы не сжимаются неограниченно; oversized active ротируется без truncate.

Директория должна принадлежать UID приложения и не быть доступной на запись группе/остальным.
Рекомендуемый режим 0700 (допустим owned 0755), новые файлы 0600. Операции используют directory FD,
точные имена, O_NOFOLLOW/O_NONBLOCK, проверку regular file/UID/link count/inode; symlink, hardlink,
чужие файлы и изменившиеся пути не удаляются. Активный файл никогда не является целью unlink/expiry.
Нельзя давать другим процессам право писать в эту директорию или запускать второй backend writer.

В квоте/метриках учитываются логические размеры active, raw/gzip archives и временного gzip одновременно.
Перед append освобождается место и под следующую запись. Если места нет или FS отказала,
некритичная запись теряется через прежний writer dropped/error counter без синхронного fallback
или рекурсивного логирования. При backlog/ошибке cleanup квота может оставаться превышенной.
Это **не filesystem quota**: kernel IO, allocation overhead, external actors и transient compression
не позволяют обещать абсолютные 2 GiB. Физический диск отдельно контролирует прежний host DISK alert.
PostgreSQL/WAL/backups и Docker stdout/Nginx logs не входят в эту квоту; их прежние volumes,
Docker max-size/max-file и резервные процедуры сохранены. SQL DELETE сам по себе не возвращает
место ОС: autovacuum/DB capacity остаются эксплуатационной обязанностью.

### Чтение и мониторинг

Timeline/readers/export сохраняют права и wire contracts. Открытый FD остаётся читаемым после
rename/unlink; гонка до open, corrupt gzip или недоступный файл дают missing/unavailable/partial.
Не читаются temp, symlinks и посторонние файлы. До шести файлов, 128 KiB compressed input и до
128 KiB decompressed data (+1 байт определения truncation) на gzip, 4096 строк / 1024 matches всего.
Для plain файлов по-прежнему читается tail. Распакованное окно gzip — начало архива, без поиска
по всей истории. Directory discovery также ограничен. Unknown/partial и отсутствие доказанной
доставки сохраняются; удаление событий меняет authorized view hash, старый cursor получает 409.
Никакого обещания полного архива или отсутствия потерь после retention нет.

Новые Prometheus families: velorian_logging_storage_bytes, storage_quota_fraction, storage_state;
archives_deleted_total, archives_compressed_total, retention_deleted_total{category};
maintenance_seconds{stage}, maintenance_errors_total{operation}, maintenance_success_timestamp_seconds{stage}.
Каждое сокращённое имя после первого имеет префикс `velorian_logging_`.
Labels только user/agent/security, sql/jsonl и фиксированные sql/rotation/compression/cleanup/lifecycle.
Существующие logging_dropped_total и queue/writer/error/flush метрики сохранены.
alpha-check.py предупреждает LOG_QUOTA_WARNING/CRITICAL по 75%/90% (конфигурируемый storage_state),
LOG_MAINTENANCE_STALE после max(900s, 3×interval) без успешного цикла с startup grace.
Новые ошибки обслуживания и потери добавлены в прежний NEW_ERRORS delta alert/локальный notify hook.
Метрики не содержат user IDs, путей или текста исключений; мониторинг не логирует ошибки обратно в sink.

### Проверки и ограничения приёмки

- Один итоговый профильный backend-прогон: **435 passed, 2 skipped / 13.02s**, без предупреждений.
  Пропуски — новые PostgreSQL row-lock semantics и прежний user_activity_storage row-lock тест в SQLite.
  Покрыты writers/overflow/drop/shutdown, Activity/Security Audit/purge, бюджеты/usage, Groq cleanup H1,
  Timeline/экспорт/ACL/пагинация, API contracts и операторский monitor.
- Изолированный PostgreSQL (tmpfs, отдельные случайные schemas): **11 passed / 1.20s**.
  Проверены UTC-границы User/Agent/Security, batch/idempotence, реальные DELETE trigger rollback,
  SKIP LOCKED и последующая очистка, сохранение GenerationRun/MemoryExtractionRun/messages/users,
  canonical AIUsageEvent/cost и ledger/receipt, неизвестных legacy/критических role receipts.
- Финальная проверка выявила crash publication→unlink и oversized legacy active. После новых падающих
  регрессий исправлены только эти файловые ветви; адресный повтор writer/rotation/lifecycle/Timeline/
  readers/экспорта: **92 passed / 4.07s**, без предупреждений. Наборы пересекаются и не суммируются.
- Также проверены corrupt deflate, bounded gzip expansion, symlink/hardlink/shared directory rejection,
  квота с incoming record, scratch peak gauge, ошибка/прерывание сжатия, stale temp, конкурентный FD reader,
  неизвестная/partial история и 409 после expiry. Старые Groq cleanup гарантии не ослаблены.
- Compose `config --quiet` пройден с синтетическими environment values и `--env-file /dev/null`;
  git diff --check пройден. Тестовые PostgreSQL контейнер и сеть velorian-log6 удалены, S3 не запускался.

Использованы только временные директории и синтетические данные. Полный regression/load, frontend,
реальные AI/рабочие ресурсы и deployment не запускались. LOG.7 не начат; полный регресс и нагрузка
остаются его задачей. Эксплуатационные ограничения: soft quota, best-effort JSONL, finite read window,
нельзя прервать зависший kernel IO, нет отдельного agent/error файла, usage retention отложен.
Применены skill-router, Software Architecture, TDD и Verification Before Completion.

## LOG.7 — итоговая комплексная приёмка

Проверен application HEAD `2cfa8840a6087ede66137e19083f31886cd1effa`. Вердикт **GO**, Critical/High
в проверенном объёме не обнаружены. Полный backend: 1100 passed, 2 SQLite skips; frontend: 265 passed;
PG/S3: 72 passed; PG Logging: 46 passed. Наборы пересекаются; дополнительные boundary/browser/live
probes и условия окружения приведены в [финальном протоколе](logging-final-acceptance.md).

В рамках приёмки исправлены только test isolation/schema/UUID fixtures, добавлены test-only configs
и воспроизводимые harnesses; продуктовый код, схемы/retention/API не менялись. Измеренный overhead
не скрывается: stress p95 до +42.9% относительно main, default read-only control +3.9% при 15 сессиях;
профили не являются production SLO. Закрытая Alpha всё ещё требует реального host/TLS/IAM/offsite/
providers/budgets/notifications review. Неизвестные стоимости и finite/lossy история остаются такими.
LOG.8, merge и deployment не выполнялись.
