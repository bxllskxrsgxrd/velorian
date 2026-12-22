# Logging & Observability — LOG.0 / LOG.1

## Статус и границы

LOG.0 — диагностика и согласованное направление развития; LOG.1 — контракт и privacy-граница.
Исходная ревизия LOG.1: `47b0ca8e3412a75c751d572193c6c49f09b18b38`, ветка `feat/logging-observability`.
Это основа последующей инструментализации, а не реализация Generation Timeline или полного Security Audit.

Сохранён модульный монолит FastAPI, один существующий `velorian.observability`, JSONL,
Prometheus и SQL-хранилища. Новых зависимостей, таблиц, миграций, очередей, API и UI нет.
Синхронный RotatingFileHandler и существующие deferred SQL writes не заменены.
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
Полноценная передача этих связей через middleware, worker и MemoryJob отложена в LOG.1.1.

Существующий `log_technical_event(level, event, **fields)` продолжает выдавать плоскую историческую
проекцию **v0** (`event`, `timestamp`, `run_id`, остальные прежние поля). Она проверяется тем же registry,
но не переименовывается в v1 и не получает выдуманный event_id или новые связи.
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
| LOG.1.1 | Передача новых server operation/request/run/usage/parent связей через HTTP, worker, MemoryJob; без изменения idempotency/budget semantics |
| LOG.2 | User Activity и полный Security Audit, необходимые миграции и атомарность критических изменений |
| LOG.3 | Agent milestones для context/files/RAG/Memory, bounded instrumentation, без содержимого и лишних AI-вызовов |
| LOG.4 | Generation Timeline: причинные связи, provider/request TTFT, commit/handoff/terminal; не путать HTTP 200 и успешный stream, publication и receipt |
| LOG.5 | RBAC, безопасные SQL-readers/UI и ограниченный owner export с аудитом; никаких raw-файлов |
| LOG.6 | Bounded writers/batching, учёт потерь и shutdown, retention/cleanup/quotas/rotation; раннюю часть writer делать до массовой инструментализации |
| LOG.7 | Комплексная приёмка, privacy/failure/performance проверки на изолированном стенде |

Сейчас не выполняются эти этапы, полные backend/PostgreSQL/S3/frontend/Docker/browser/load проверки
и проверка реальной инфраструктуры. Успех LOG.1 не является разрешением на deployment или допуск Alpha.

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
В рамках LOG.1 блокеров не выявлено; ограничения физической доставки, retention, полного аудита и
передачи v1-связей остаются границами последующих этапов. Контракт готов для LOG.1.1.
