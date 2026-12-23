# Logging & Observability — финальная приёмка LOG.7

## Вердикт

**GO — Logging & Observability готов к локальному fast-forward-объединению с main.**
Critical/High-блокеров в проверенном объёме не обнаружено. Ни merge, ни deployment не выполнялись.
Это не допуск реальных пользователей: реальные инфраструктура, AI-провайдеры, бюджеты и операторские
каналы остаются отдельными gates Production Readiness.

Проверен application HEAD `2cfa8840a6087ede66137e19083f31886cd1effa`, ветка feat/logging-observability,
23 декабря 2026 UTC. Начальные branch/HEAD соответствовали заданию, индекс и рабочее дерево были чистыми.
В LOG.7 изменены только тестовые fixtures/ожидания, изолированные test configs, acceptance harnesses и
документация. Продуктовый код, зависимости, API, политика retention и схема БД не менялись.

## Окружение и изоляция

Host Darwin arm64, native Python 3.14.6 / Node 24.18.0. Docker 29.7.2, Linux aarch64 VM,
8 CPU / 8319770624 bytes RAM. Production-подобный backend Python 3.12.16: один Uvicorn worker,
2 CPU / 2 GiB / 128 PID; PostgreSQL 17, реальный S3-compatible SeaweedFS, Nginx HTTPS/mTLS.
Builder использует закреплённые Dockerfile/lockfile, runtime backend dependencies с main не различаются.
Собраны velorian-backend/frontend:log7-2cfa884; backend image ID
`sha256:280f68031b58ccda598976dfe62d41867a83e620ec9f573481753db3a02edfce`, frontend manifest ID
`sha256:4217dd1067f314a1050e112eb5e805b3f408f98007225f83107379ec43378816`.

Два созданных тестовых Compose-проекта: velorian-pr4-recovery (существующий restore harness требует
это имя) и velorian-pr61-acceptance (production-подобный harness). Только временные DB/schemas/buckets,
volumes, файлы и сертификаты. 15 synthetic accounts/certificates, USER/ADMIN/OWNER, проекты, ordinary/
scoped conversations, Memory; одна ordinary history содержит 200 сообщений. Groq заменён только SDK
mock transport, Gemini проверен local mocks/профильными тестами. Реальных AI-запросов не было.
Бюджеты 10/20 USD и цены 1 USD/million в test env — синтетические настройки, не лимиты реальной Alpha.
Пользовательские БД/backend/data/журналы не использовались; Docker/сборки получают явный test env.

## Матрица и результаты

| Группа | Проверка | Результат |
| --- | --- | --- |
| Backend | Полный изолированный suite, Security Audit первым, затем все test_*.py в tests | **1100 passed, 2 skipped / 61.62s** |
| Дополнительная граница | Реальные gauge 75%/90%, quota cleanup и сохранение active | **1 passed / 0.03s**, добавлен после полного прогона |
| Frontend | Полный suite с envDir=false | **265 passed / 38 files / 11.70s** |
| PostgreSQL/S3 | Полный integration suite, включая настоящий backup/restore | **72 passed / 48.38s** |
| PostgreSQL logging | diagnostic/security/activity/export migrations, replay/purge, retention | **46 passed / 7.87s** |
| ESLint / TypeScript | npm run lint; tsc -b в production build; отдельно новые test configs | exit 0 |
| Production build | npm run build -- --config e2e/observability.vite.config.ts | exit 0, 425 modules, main JS 414.80 kB / gzip 125.40 kB |
| Docker / Compose | backend/frontend build, healthy HTTPS/mTLS startup; Compose parsing | пройдены |
| npm audit | полный graph / --omit=dev | **0 / 0 уязвимостей**, официальный registry |
| Production UI + synthetic API | observability/export, pagination/409, light/dark, desktop/mobile | **6 passed / 12.0s** |
| Live production UI | реальные backend/PG/S3/Nginx, mock только AI | chat/Projects/Memory/reload/reconnect; четыре layout/theme режима admin readers/Timeline/export; completed/stopped/failed — пройдены |
| Privacy | canary в HTTP prompt/path/query/header; проверка SQL/envelopes/JSONL/gzip/API/Timeline/export/metrics | совпадений в диагностике нет |
| Outage | остановка только test PostgreSQL, bounded recovery | live 200, ready 503, экспорт 500 без файла; после start ready/export 200 |
| Статика | git diff --check; синтаксис acceptance Python/JS | пройдены |

Наборы пересекаются и не суммируются. Два SQLite-пропуска — PostgreSQL row-lock checks в log_retention
и user_activity_storage; они выполнены в реальном PostgreSQL-наборе. Документированный порядок полного
backend-прогона сохранён; независимость всех возможных перестановок не заявляется.

### Найденные проблемы тестовой инфраструктуры

Первый полный backend-прогон: **1095 passed, 5 failed, 2 skipped / 70.92s**:

- test_readers_enforce_live_roles[owner]: test_analytics_scopes_nulls_pagination_filters_and_read_only
  оставлял OWNER, нарушая уникальность следующей fixture. Воспроизведено парой тестов; analytics-тест
  теперь снимает только собственную временную роль после проверок.
- test_create_role_change_audits_is_idempotent, test_create_observability_events_is_idempotent,
  test_create_generation_runs_is_idempotent: точные expected column sets не включали согласованные LOG
  поля. Ожидания дополнены конкретными полями; проверки не заменялись подмножеством/ORM-копией.
- test_bootstrap_owner_cli_is_one_time_and_rejects_unknown_user: legacy fixture использовала first/second
  вместо UUID и не создавала таблицу обязательного Security Audit при замоканном init_database.
  Fixture приведена к действующему контракту; все one-owner/unknown-user assertions сохранены.

Адресный повтор — **37 passed / 2.23s**, затем полный green run выше. Продуктовые проверки/guards не ослаблены.
Первый frontend runner дал 265 passed, но прежний Vitest config не запрещал dotenv при существующем
frontend/.env. Этот результат исключён из изолированной приёмки; значения не инспектировались и не
выводились. Добавлен vitest.acceptance.config.ts с envDir=false, повторён полный suite.
Первый integration запуск дал 72 setup errors до выполнения сценариев: контейнеры ещё не завершили
readiness. После readiness выполнен один фактический полный набор. npm audit сначала был недоступен
из sandbox; успешный повтор использовал пустые отдельные user/global npm configs и временный cache.
В новом browser harness исправлено только неверное ожидание заголовка «Действия пользователей»:
фактический heading — «Активность». Неудачные setup/harness attempts не выдаются за pass продукта.

## Сквозные и финансовые гарантии

Полный backend/PG-набор подтверждает HTTP→GenerationRun→provider→AIUsageEvent→MemoryJob,
параллельную user/project/conversation изоляцию, persisted origin после restart/eviction,
retry/edit/compact с отдельными usage IDs, Stop/reconnect и отсутствие нового dispatch/TTFT при reconnect.
Проверены idempotent deferred/replay, исторические NULL links, causal parent/sequence, unknown/null/partial.
Оценочные context tokens отделены от provider usage; неизвестная стоимость/TTFT не становятся нулём.

Локальный controlled slow stream: server monotonic TTFT **1007.807ms**, client first delta **1076.450ms**;
с учётом reconnect — ровно **1 provider call**. HTTP client first-delta в нагрузке — 1111.8..1187.7ms
при заданном mock delay 1s; это включает контекст/допуск/HTTP, не является server TTFT или реальным AI SLA.
Исходный Groq SDK H1 с локальным transport и cleanup/повторной отменой прошёл без ослабления.
После нагрузки/ошибки/отмены active operations, mock transport, checked-out pool и очереди освобождены.

AIUsageEvent остаётся финансовым источником, ledger/receipts не очищаются/не дублируются.
Дополнительный live state probe подтвердил app=user суммы spent/reserved, неотрицательные значения,
наличие удержанных unknown резервов после Stop, 16 receipts, ноль активных операций и processing temp.
Unknown расходы не освобождались ради теста. Проверки бюджета/AI-off/лимитов 1/user, 2/process,
heavy file worker=1 выполнены; реальные провайдеры в этом этапе не проверялись.

## Миграции и восстановление

Fresh/idempotent/partial schema, CHECK/индексы/markers и replay проверены на SQLite и PostgreSQL.
Отдельно старый код извлечён из main `47b0ca8e3412a75c751d572193c6c49f09b18b38` через git archive,
без worktree/переключения ветки. Его реальные модели/seed создали Production Readiness-схему и
operational данные, включая GenerationRun, MemoryExtractionRun, RoleChangeAudit и AI usage/ledger receipt.
После повторного init_database/run_migrations текущим кодом fingerprints всех исходных колонок сохранены:

| DB | Исторические таблицы | Строки | Дополнительные подтверждения |
| --- | ---: | ---: | --- |
| SQLite | 18 | 328 | повторное применение, markers, NULL origin, чтение старым main без downgrade |
| PostgreSQL | 18 | 403 | те же инварианты; startup и live/ready старого main после upgrade |

Исторические значения и связи не выдумывались; новые diagnostic links оставались NULL.
Rollback означает согласованную старую версию приложения/UI, не downgrade DDL; старый main не получает
новые observability API/гарантии только потому, что может прочитать добавочную схему.
Backup/restore актуальной схемы: PostgreSQL + **4 S3 objects**, DB/S3 restore **0.646s**,
с startup/HTTP **2.506s**, recovery-hold=True, operator erasure verified. Это локальные синтетические
времена; подтверждённая целевая политика Alpha RPO≤24h/RTO≤4h требует отдельной проверки offsite/host.

## Безопасность, отказоустойчивость и retention

Проверены backend RBAC USER/ADMIN/OWNER, revocation живой роли, ID substitution/foreign scopes,
CSRF, OWNER-only POST export, обязательный commit Security Audit до выдачи файла и rollback бизнес-действия
при отказе критического аудита. Purge удаляет Activity, обезличивает Security Audit/RoleChangeAudit,
replay не восстанавливает удалённые IDs. Полная анонимность экспорта не заявляется: локальные aliases,
структура связей/модель/относительное время остаются сопоставимыми; UI предупреждение проверено.

Canary LOG7_PRIVATE_PAYLOAD_8a14 прошла через реальные запросы. Проверены SQL telemetry/envelopes,
до 41 принадлежащего тесту plain/gzip файла (ограниченное чтение), admin APIs/Timeline/export и Prometheus.
Тексты обычных сообщений по назначению сохраняются в scoped operational Message, не включались в
диагностические проекции. Pattern/cookie/JWT/key/exception/content canaries дополнительно покрыты
контрактными/regression tests. Исторические external logs/backup полным privacy-remediation не объявляются.

SQL/JSONL overflow, unknown commit, file read/write/rotation/gzip failure, прерывание компрессии,
concurrent read/rename/unlink, symlink/hardlink/shared directory rejection, fixed temp и shutdown
подтверждены профильными тестами. Реальная остановка PostgreSQL не выдала export attachment при 500;
500 здесь безопасно закрывает доступ, но не обещает единый availability error code. Некритичные
writer ошибки тестируются отдельно при доступной основной БД: бизнес-результат не меняется.

Retention подтверждён: SQL User 90d, Agent 30d, Security 180d; JSONL 14d, active 50 MiB,
soft quota 2 GiB, warning/critical 75%/90%. Точная UTC-граница и batches/restart/rollback сохранены.
AI Usage автоматом не удаляется, канонический role audit/операционные таблицы не являются TTL targets.
Пороговая проверка использует реальные byte gauges и active file; при квоте удаляется архив, active сохраняется.
Смешанный live pressure: **1200 expired SQL events** удалены при **450 read HTTP**, unexpected=0;
JSONL rotation/compression продолжали работать. Unknown/partial и 409 при изменении истории сохранены.
Пагинация не превращает ограниченное окно в полный архив.

## Нагрузка и сравнение

Одинаковые HTTPS/mTLS read paths: projects list, conversations list, ordinary conversation history,
по 30 запросов/session; 5/10/15 сессий = 150/300/450 запросов на вариант. Candidate/main полные
сценарии также выполняли generation/Stop/reconnect/Memory и документы. Main извлечён из указанного
коммита без переключения ветки, запускался в том же image/runtime/CPU/RAM и mock fixture, с отдельной БД.
Текущий read-only default control использовал обновлённый сохранённый baseline dataset и свежий backend.
Это ограниченный последовательный контроль, не рандомизированный benchmark или production SLO.

Стресс-настройки намеренно сильнее Alpha defaults: active 16 KiB, rotation/maintenance 1s, quota 256 KiB.
Default control: active 50 MiB, rotation 86400s, maintenance 300s, quota 2 GiB.
Main знает прежний size cap, но не новые time/gzip/retention параметры; это часть измеряемого отличия.

| Вариант | Сессии | HTTP 200 | p50 ms | p95 ms | p99 ms | max ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| main control | 5 | 150/150 | 13.29 | 36.13 | 59.54 | 78.80 |
| main control | 10 | 300/300 | 26.61 | 52.47 | 85.83 | 107.20 |
| main control | 15 | 450/450 | 38.81 | 81.50 | 103.51 | 113.59 |
| candidate stress | 5 | 150/150 | 17.26 | 36.67 | 49.14 | 50.25 |
| candidate stress | 10 | 300/300 | 34.60 | 64.85 | 103.70 | 112.61 |
| candidate stress | 15 | 450/450 | 51.33 | 116.45 | 142.89 | 175.63 |
| candidate defaults, read-only | 5 | 150/150 | 15.79 | 45.40 | 75.87 | 88.03 |
| candidate defaults, read-only | 10 | 300/300 | 31.96 | 59.38 | 87.55 | 117.96 |
| candidate defaults, read-only | 15 | 450/450 | 48.98 | 84.66 | 125.90 | 135.60 |

Unexpected HTTP=0 во всех вариантах. p95 stress относительно main: **+1.5%/+23.6%/+42.9%**;
default control: **+25.6%/+13.2%/+3.9%**. Рост не скрывается: появляется примерно 0.9–1.2ms CPU/read,
а не нулевой overhead. Конфигурация/прогрев влияют на tail; точное разложение без профилирования неизвестно.
На default control p95 при 15 сессиях 84.66ms, p99 125.90ms; утверждать произвольный жёсткий SLO нельзя.
Нет оснований переносить этот результат на real AI/целевой host или обещать отсутствие регрессии.

Исторические PR p95 44.31/50.60/81.52ms — прежние измерения, а не новый baseline. Новое main control
практически совпало при 15 сессиях (81.50ms), но разные revisions, host load и предшествующий UI-прогрев
не позволяют считать все historical/candidate различия чистым эффектом Logging.

| Показатель candidate stress | Наблюдение |
| --- | --- |
| Generation admission | В каждой 5/10/15 волне 2 допуска, 3/8/13 controlled refusals; unexpected=0 |
| Event loop | p95 lag histogram bucket ≤10ms в stress/main; ≤5ms в default control, не точное percentile значение |
| CPU/RAM | sampled backend CPU peak 135.61% из 200%; RSS peak 421515264 bytes (~402MiB) после admin/UI прогрева |
| Сопоставимость RAM | stress до/после: ~398/402MiB; main холодный ~151/162MiB; fresh candidate default после ~177MiB. Разные прогревы, разницу нельзя объявлять утечкой/чистым overhead |
| SQL pool | sampled checked-out peak 14 (<30 = 10+20), после 0; в main control sampled 9 |
| Очереди | sampled SQL waiting 0, JSONL peak 310/2048, inflight peak 3; после обе queue/inflight=0 |
| Transactions | 21 commit attempts touching logging tables за candidate mixed load vs 13 main; включают обязательные/канонические writes, не только deferred Activity; hook вызывается до driver ack, это не подтверждённые финансовые commits |
| JSONL потери | dropped delta=0 за измеренное stress окно; не обещание exactly-once для остальных условий |
| Файлы | 81 gzip / 78 archive deletions за stress окно, bounded temp/owners |
| Обслуживание | 19 SQL cycles, mean 20.28ms; 97 JSONL passes, mean 30.65ms за stress окно |
| Async/threads | sampled peak 44 asyncio tasks / 31 threads; после mixed load 4 / 9 до закрытия клиентов. Фиксированные owners, хвост ресурсов освобождён |
| Documents | OCR 2500×1600: 1 success 1.230s + 2 controlled FILE_PROCESSING_BUSY; DOCX500 0.255s, PDF90 0.252s |

Sampling не доказывает абсолютные пики. Baseline CPU peak 109.55%, fresh default read-only candidate 91.04%,
но CPU peak разных mixed/read-only фаз также не является чистым сравнением стоимости функции.
OCR/PDF — синтетические документы, не предел сложности реальных пользовательских файлов.

## Мониторинг и эксплуатационные ограничения

Реальная alpha-check snapshot-команда без внешнего notify hook обнаружила ожидаемые UNKNOWN_AI_COST и
NEW_ERRORS после Stop/provider fault/DB outage; ready=True, unhealthy=False, log_maintenance_stale=False,
queues пусты. Локальный notify hook отдельно покрыт test_alpha_monitor, реальным людям сообщения не отправлялись.
Согласованные labels остаются конечными; метрики не включают user IDs/paths/error text.

| Класс | Ограничение / наблюдение | Решение |
| --- | --- | --- |
| Critical / High | Не обнаружены в проверенном объёме | GO для объединения, не для production запуска |
| Medium M1 | Общие UI-сообщения budget/AI-off при сохранённых безопасных API codes | Ранее известное ограничение, лимиты/fail-closed сохранены; отдельная UX-задача |
| Medium M2 | Измеренный overhead, особенно stress gzip/rotation (+42.9% p95 при 15); default +3.9% в этой точке | Optional LOG.7.1.1: profiling и согласование SLO/host capacity; не скрывать tail/прогрев и не менять лимиты ради benchmark |
| Medium | Rated-response KB: повторный source_message_id отклоняет сохранение bundle | Известный дефект вне Logging; rollback/отсутствие ложного success подтверждены, отдельная продуктовая задача |
| Medium | Best-effort telemetry, finite Timeline window, soft quota | Документированный контракт; unknown/partial и loss counters обязательны, не exactly-once |
| Medium | AI Usage растёт, canonical finances/receipts не имеют TTL cleanup | Отложено до отдельного финансово безопасного решения; следить за PostgreSQL/WAL/backups |
| Medium | Один backend, без distributed lease/cleanup coordination | Согласованная Alpha архитектура; не масштабировать workers без нового решения |
| Low | Исправленная зависимость OWNER fixture и старые schema/UUID ожидания; полный run по известному порядку | Optional LOG.7.1.2: дальнейшая изоляция fixtures/random-order проверка; текущий green подтверждён без ослабления guards |
| Low L1 | main JS 414.80kB / gzip125.40kB | Прежний >500kB warning отсутствует; initial bundle всё ещё требует контроля на медленных клиентах |
| Low L2 | На 1440px sidebar «Администрирование» переносит последний символ | Визуально подтверждено, управление доступно/overflow нет; optional LOG.7.1.3, дизайн в приёмке не менялся |
| Low | При полной DB outage export возвращает 500, а ready 503 | Fail-closed подтверждён, файла нет; унификация availability codes — отдельная задача |
| Unknown | Real Groq/Gemini latency/pricing/error behaviour, Linux host capacity, DNS/firewall IPv6, actual offsite restore и реальные уведомления | Обязательные инфраструктурные gates PR.6.2 перед приглашением пользователей |

GO выбран с учётом абсолютных наблюдавшихся задержек, контролируемых отказов, ресурсного запаса и
сохранённых обязательных гарантий в согласованной архитектуре 5–15 участников. Нет согласованного
численного SLO, нет статистической гарантии неизменности производительности; Medium M2 остаётся явно
открытым. Если для Alpha нужен более жёсткий SLO, его следует согласовать и проверить до допуска.

## Воспроизведение

Применены skill-router, Verification Before Completion, Webapp Testing и Systematic Debugging.
Использован существующий JS Playwright, Python Playwright/новые зависимости не устанавливались.

- Полный native backend: env -i PATH=... PYTHON_DOTENV_DISABLED=1, .venv/bin/python -m pytest -q;
  явный список всех tests/test_*.py, сначала test_security_audit.py и test_security_audit_storage.py,
  затем остальные sorted; --tb=short --show-capture=no -ra.
- Frontend: npm test -- --config vitest.acceptance.config.ts; npm run lint;
  npm run build -- --config e2e/observability.vite.config.ts;
  playwright test --config playwright.acceptance.config.ts; npm audit и --omit=dev с пустым npm config.
- PG/S3: существующий integration compose, project velorian-pr4-recovery; pytest integration_tests.
  LOG21_TEST_PG=1: diagnostic_storage, security_audit_storage, user_activity_storage,
  export_audit_migration, log_retention. Никакого fallback на SQLite.
- backend/release_tests/prepare_logging.py ROOT --revision log7-candidate расширяет прежний prepare,
  создаёт только частный synthetic stand, observer fixture и stress env. Build/up/seed используют
  docker-compose.yml + ROOT/override.yaml, явный ROOT/test.env, project velorian-pr61-acceptance.
  Bucket создаётся через S3FileStorage только в этом fresh target; release_seed.py требует пустую БД.
- logging_load.py ROOT --label current --documents; logging_browser.cjs ROOT;
  logging_pressure.py ROOT; logging_privacy.py ROOT; logging_timings.py ROOT; logging_outage.py ROOT.
  Все scripts фиксируют отчёты только в ROOT. final_browser.cjs повторяет проверку chat/Projects/Memory
  и reload/reconnect через реальные API. Outage script останавливает только test postgres.
- Для main control: git archive указанного commit backend/app в отдельную /tmp tree; отдельная
  PostgreSQL DB и RO mount /app/app при остановленном test backend. Тот же image и limits, новый seed.
  One-off контейнеры с фиксированным IP запускаются только при остановленном backend, PYTHONPATH=/app.
  logging_upgrade.py snapshot/upgrade/rollback-read сохраняет fingerprints исходных колонок;
  SQLite аналогично использует явный temporary DATABASE_URL и PYTHON_DOTENV_DISABLED=1.
  Default control меняет только test env limits/DB, запускает logging_load.py --read-only.

Нельзя переносить test.env, CA/private keys, cookies, downloads, dumps или raw runtime reports в Git.
Нельзя запускать эти сценарии против рабочих URL/DB/buckets. Сохранены только reproducible test code и
сводный протокол; рабочая ветка не переключалась, образ main не публиковался.

Сохранённые prepare_logging/logging_fixture повторно проверены на fresh disposable volume: startup/health,
server TTFT 1013.403ms, client first delta 1094.071ms, один dispatch с reconnect. В новом timings probe
исправлена только обработка отсутствующего до первого increment finite-label Counter child; это известный
ноль вызовов нового mock-процесса, не подмена неизвестного TTFT/usage/cost. Измерительный observer имеет
тот же код, что использовался при нагрузке; production app от этого не меняется.

## Завершение и ресурсы

Удалены созданные контейнеры, сети и volumes обоих test projects, уникальные log7 Docker image tags,
private acceptance/repro roots с сертификатами/ключами, seed/download/state данными, baseline archive
и временный npm cache/config. Проверки по Compose labels не находят оставшихся контейнеров/volumes.
Базовые Docker cache images, стандартные pytest caches и существующий synthetic integration summary
не очищались глобально, чтобы не удалять чужие/предшествующие артефакты. Секреты и runtime dataset в Git
не включаются. Ветки не переключались, push/merge/rebase/reset/deployment не выполнялись.

Перед финальной фиксацией проверяются staged diff, отсутствие посторонних файлов/секретов и ancestry
локальной main. Коммит приёмки содержит только относящиеся тесты/harnesses/configs и документацию.
Реальный Alpha checklist: Linux sizing и default/stress SLO; DNS/TLS/mTLS renewal/revocation и IPv6
firewall; PostgreSQL/S3 IAM/volumes/quota; явные AI budgets/pricing и минимальные реальные provider probes;
offsite backup + restore/recovery-hold drill; проверенный настоящий operator notification channel.
LOG.8, merge и развёртывание этим протоколом не разрешены и не начинались.
