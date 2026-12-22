# PR.6.1 — повторная итоговая техническая приёмка

22 декабря 2026. Проверенная ревизия `fe688b5cadb45bea34653de65b3f1c506b0f0654`, `feat/production-readiness`.

**GO только для перехода к проверке реальной инфраструктуры PR.6.2. Допуск реальных пользователей и deployment не разрешены этой приёмкой.** В проверенном объёме открытых Critical/High нет. Ниже сохранён исторический протокол NO-GO от 21 декабря; его результаты относятся к прежней ревизии и не заменяют текущую матрицу.

| Проверка текущей версии | Результат |
| --- | --- |
| Полный изолированный backend | **693 passed, 40,56s**, без предупреждений; H1, Stop/reconnect, slots и отменённые бюджеты включены, повторно не суммируются |
| Полный настоящий PostgreSQL/S3 | **72 passed, 45,39s**, включая backup/restore, isolation и reliability; отдельный `velorian-pr4-recovery` |
| Frontend/build/dependencies | Переиспользованы неизменившиеся результаты PR.6.1.3: 217 tests/35 files, ESLint, npm ci, production/Docker build, оба npm audit =0; [точные версии и риски](alpha-build-dependencies.md) |
| H1 | Закрыт PR.6.1.1; исходный H1 без ослабления прошёл в полном suite; матрица реального Groq SDK с локальным transport проверяет EOF, повторную отмену, исключения, Stop/timeout и неизвестный резерв |
| H2 | Закрыт PR.6.1.2; свежий browser smoke на текущих images через production Nginx/mTLS: 8 типов маршрутов, direct/reload, back/forward, Cmd+K, streaming, Stop, 404 для assets; 123 asset responses без ошибок, console/page errors=0 |
| Browser reconnect | Reload сохраняет тот же GenerationRun; до Memory probes зафиксирован ровно один POST stream. Дополнительные два POST относятся к отдельным Memory probes, а не replay |
| U1 | Закрыт: own project 02, второй own project 22, обычный chat/global, возврат к project 02; чужой conversation=404; запрещённые маркеры отсутствуют |
| Отказы AI | Свежие UI проверки `AI_USER_BUDGET_EXHAUSTED` и `AI_PAID_CALLS_DISABLED`; read API=200. M1 остаётся Medium: причина отказа отображается общим текстом |
| H1 нагрузочная регрессия | 4 волны по 5 пользователей: 8 допусков/12 controlled refusals; конкурентный Stop, duplicate request/reconnect, лимиты 1/user и 2/process; transport active, generation/Memory/file gauges и checked-out SQL=0 после завершения |
| Финансы/restart | Read-only state fixture подтвердила unknown reserves, неотрицательные суммы и app=sum(users), отсутствие active operations/temp processing dirs после recreate |
| Release CI | Локальные Dockerfile/lock/build context проверены. `.github/workflows` отсутствует в HEAD; `git ls-remote --heads origin feat/production-readiness` вернул пустой результат. Удалённые secrets/environments/permissions/logs не проверены и не утверждаются |

Scoped Memory проверялся детерминированными `Global synthetic language`, `Private project fact 02`, `Private project fact 22`; transport fixture извлекает эти строки из фактически сформированного списка AI messages, а не придумывает ответ по URL. Первый Memory UI запуск пересёкся с load test и получил контролируемый отказ; затем обнаружена гонка harness после Stop. Сценарий повторён последовательно с ожиданием завершения и проверкой HTTP stream, без изменения бизнес-кода или лимитов. При финальном review исправлено сравнение отсутствующего `generation.id`: текущий harness требует непустой `generation.runId` до reload и его точное совпадение после reload; этот сценарий проверен заново. Второй проект и marker созданы только в disposable DB. Отдельные backend/PG scope tests подтверждают owner filtering и недоступность чужой Memory. UI управления Memory не добавлялся.

Историческая нагрузка переиспользуется: 900 успешных read HTTP; p95 44/51/82ms для 5/10/15 сессий; sampled RAM ~222MiB, CPU 124%. Это измерения предыдущей ревизии, **не новые замеры**. File worker=1 и файловая конкуренция переиспользованы, так как document pipeline не менялся. Текущая адресная нагрузка проверяла только затронутые H1 пути; отсутствие реальных сетевых socket leaks провайдера по mock transport не утверждается.

Release CI: оба Dockerfile используют pinned base digests; frontend build stage выполняет locked npm ci, затем build и копирует только dist в Nginx. Frontend `.dockerignore` исключает `.env`, node_modules/dist/logs; backend Dockerfile копирует только requirements/app/log config, без backend/data и dotenv. На тестовом стенде использовались отдельные synthetic configs/keys/volumes, AI transport mock, без production-secret mounts. Локальная сборка и тестирование отделены от deployment; это не доказывает separation/minimal token permissions или отсутствие секретов в реальном GitHub Actions, поскольку workflow и удалённая branch отсутствуют. Проверить environment protections, permissions, fork/PR secret policy и redaction реальных логов в PR.6.2 до допуска Alpha. Настройки GitHub не менялись.

Оставшиеся ограничения: Medium M1 (общий UI текст policy отказов); Low L1 (main JS chunk >500KiB); реальные AI/provider latency не измерены; web/search с платными tools остаётся заблокирован `AI_PRICING_UNAVAILABLE` до согласования тарификации. Реальная CI policy — Unknown, обязательный gate PR.6.2. Известных npm advisories в проверенном lockfile не осталось, это не аудит OS/Python или будущих публикаций.

## Обязательные gates PR.6.2

- Подтвердить реальный Linux host, квоты/диск/нагрузку и запас для 5–15 участников.
- Проверить внешний firewall/IPv6, HTTPS/mTLS/CRL индивидуальный отзыв, private backend/DB/metrics ports.
- Настроить реальные DNS/TLS/IAM/S3, согласованные бюджеты/цены и операторское отключение; не переносить synthetic limits/keys.
- Подтвердить фактический release CI: trusted checkout, locked install, pinned toolchain, least privilege, защищённые deployment environments, отсутствие production secrets в недоверенных задачах/логах; сохранить digests конечных артефактов.
- Проверить offsite backup/restore и erasure journal на реальных объёмах с RPO≤24h/RTO≤4h.
- Подтвердить alerts/on-call/privacy и проинформировать участников/операторов о M1 и недоступных tools.
- Только после этих gates решать допуск реальных пользователей; сама PR.6.2 в этой работе не выполнялась.

После проверок удалены собственные контейнеры, сети, volumes и test image tags двух проектов; отсутствие project labels подтверждено. Временный каталог synthetic TLS/env/seed удалён.

Новые воспроизводимые harness: `final_browser.cjs`, `final_memory_seed.py` → `final_memory_browser.cjs`, `final_load.py` в `backend/release_tests`. Сырые результаты текущего запуска: `/tmp/pr61-final-*.log/json`. Не включать в Git runtime TLS keys, env, cookies или seed data.

---

## Исторический протокол первоначальной приёмки (21 декабря)

# PR.6.1 — итоговая техническая приёмка

21 декабря 2026 года. Исходная ревизия `e78a1dfb1cd00827bb092f149afbc89a3b26d8bb`, ветка `feat/production-readiness`.

**Вердикт: NO-GO для перехода к PR.6.2/развёртыванию.** Обнаружены два High-блокера; успешный acceptance-коммит не создаётся. Production Alpha не готова к запуску. Бизнес-код, схема и лимиты приложения не менялись. Исправлен только устаревший integration assertion, добавлены тесты и этот протокол.

## Матрица и критерии

| Группа | Критерий | Результат |
| --- | --- | --- |
| Backend | Полный исходный suite и новые найденные регрессии | Исходный 668 passed; финальный **668 passed, 1 failed**, H1 |
| Frontend | Полный suite | **217 passed / 35 files**, 31,18s |
| PostgreSQL/S3 | Полный suite, настоящий PG/S3, без fallback | **72 passed**, 45,06s после актуализации точного 429 assertion |
| ESLint | Исходная команда без подавления ошибок | **exit 0** |
| Frontend production build / Docker | Сборки и healthy старт реального backend/frontend | Пройдены, есть известное предупреждение о JS chunk >500 KiB |
| Браузер | Настоящие API, mock только AI transport; desktop/mobile/dark | Частично пройден; reload/deep links **failed H2**; scoped Memory UI **Unknown U1** |
| 5/10/15 сессий | 1 генерация/user, 2/process, 1 file worker, controlled 429 отдельно | 900 read операций 200; в каждой волне 2 генерации и ожидаемые отказы |
| Ресурсы/завершение | Нет остающихся операций/transport resources | Логические операции/SQL/temp освобождены; provider response cleanup **failed H1** |
| Сбои и расходы | Нет сброса расходов/резервов/hold или повторной отправки | Полный PG suite и отдельная проверка recreate/hold пройдены; H1 требует исправления lifetime транспорта |
| Периметр/роли/privacy | Закрытая регистрация, CSRF/CORS, Secure cookies, isolation/private metrics/ports | Свежие проверки + явно указанные переиспользованные гарантии PR.5 |
| Build supply chain | Оценены dev/build advisories, не только runtime | Остались **18: 11 moderate, 5 high, 2 critical**; см. отдельный анализ ниже |
| Реальная инфраструктура | Только подготовить checklist PR.6.2 | Не выполнялась |

Первый integration запуск не дошёл до сценариев из-за sandbox TCP denial. С доступом к отдельным localhost-сервисам исходный набор дал 71 passed / 1 failed: тест ожидал 409 GENERATION_ALREADY_ACTIVE вместо согласованного PR.2 429 AI_USER_GENERATION_LIMIT. Assertion актуализирован без ослабления остальных проверок (ровно один run, два message, один provider call/usage). Лимиты не повышались. Ошибка отступа при редактировании теста исправлена до окончательного полного прогона. Финальный backend suite с новой регрессией: **1 failed, 668 passed за 38,58s**; это не green suite. Сама новая регрессия отдельно также воспроизводится.

## Стенд и измерения

Host Darwin arm64; Docker Linux aarch64 VM: **8 CPU, 8 319 770 624 bytes RAM**. Backend Python 3.12, один Uvicorn worker, лимит **2 CPU / 2 GiB / 128 PID**, PostgreSQL 17, реальный S3-compatible SeaweedFS. Builder Node **22.24.0**, существующий Playwright 1.62.1 с headless Chromium. Python Playwright отсутствовал; новые зависимости не устанавливались, использован имеющийся JS Playwright с DOM/screenshot reconnaissance.

Два раздельных тестовых проекта: full integration на `velorian-pr4-recovery` (имя необходимо существующему restore test), production-подобный на `velorian-pr61-acceptance`. Только собственные synthetic DB/schemas/buckets/volumes. HTTPS на `127.0.0.1:58643`, обязательный mTLS; backend/PostgreSQL не публиковались. 15 разных пользователей, отдельные клиентские сертификаты для load-клиентов; owner/admin/user, обычные и проектные диалоги, scoped Memory. Длинная история — 200 сообщений примерно по 500 символов.

В production-подобном **тестовом** env использовались явные синтетические бюджеты 10/20 USD и фиктивные цены; это не согласованные денежные лимиты реальной Alpha. Платные вызовы заменены transport fixture, настоящих provider keys/AI-запросов нет. Лимиты 1/user, 2/process, 1 heavy worker сохранены. Seed и fault controls не включены в production image.

| HTTP read wave | Операции | Успех / unexpected | p50 ms | p95 ms | max ms |
| --- | ---: | --- | ---: | ---: | ---: |
| 5 сессий | 150 | 150 / 0 | 17,08 | 44,31 | 105,74 |
| 10 сессий | 300 | 300 / 0 | 25,01 | 50,60 | 105,18 |
| 15 сессий | 450 | 450 / 0 | 39,12 | 81,52 | 108,43 |

Смешаны списки проектов/обычных диалогов и получение истории. У каждой сессии отдельные cookies, CSRF и сертификат. HTTP unexpected=0 не означает отсутствие UI-дефектов: H2 возникает и с HTTP 200.

| Generation wave | Допущено | Controlled AI_GENERATION_LIMIT | Unexpected HTTP/terminal failures |
| --- | ---: | ---: | ---: |
| 5 пользователей | 2 | 3 | 0 |
| 10 пользователей | 2 | 8 | 0 |
| 15 пользователей | 2 | 13 | 0 |

Первая дельта **1,088–1,133s** при намеренном mock delay 1s; это не latency настоящего AI. Дополнительно подтверждены одна активная генерация пользователя, две процесса, Stop, duplicate request и reconnect; строгая однократность provider/run/usage дополнительно покрыта полным PG suite. Измеренные волны после их успеха не повторялись: harness продолжен с `--resume` для следующих сценариев. Ошибки harness (обязательный assistant_message_id у reconnect и ожидание readiness после restart) исправлялись отдельно, не классифицировались как дефекты приложения.

Документы: три синхронные OCR-загрузки **2500×1600** — один успех **1,251s**, два контролируемых 429 FILE_PROCESSING_BUSY (~0,018s). DOCX из 500 параграфов — **0,246s**; PDF из 90 пустых страниц — **0,253s**. Это реальные парсеры/OCR, но PDF не является benchmark плотного сложного документа; такие объёмы ещё проверять на целевом host.

При удержании PostgreSQL row lock **2s** PATCH завершился за **2,016s**; 10 параллельных read операций завершились с max **0,0111s**. При инъекции **0,5s** задержки перед настоящим S3 get объект получен за **0,525s**, 10 параллельных read — max **0,0101s**. Таймауты/SQL rollback/heartbeat и настоящий медленный S3 HTTP-body также покрыты `integration_tests/test_document_io.py` и memory I/O tests в полном наборе.

9 sampled точек во время основных волн: backend CPU peak **124,31%** (из квоты 200% двух ядер), RAM peak **221,8 MiB / 2 GiB (10,83%)**. Main DB pool configuration 10+20; sampled checked-out peak **5**, overflow **0**. Это выборочные измерения, не гарантированные верхние границы. Зафиксирован overlap **1 GenerationRun + 1 MemoryJob**, очередь Memory 0. После нагрузки active generation/Memory/file gauges =0, pool checked-out=0, временных processing каталогов нет. При этом mock transport gauge сохранил 3 незакрытых stream; H1 проверен отдельно с настоящим SDK. Нельзя объявлять все provider resources освобождёнными.

## Браузер и контролируемые отказы

Свежий UI-вход; Secure/HttpOnly cookies; закрытая регистрация отвечает 403. Восемь отдельных сценариев обычной client-side navigation прошли: Stop/retry/edit, создание проекта/архив/readonly composer/restore, создание KB, chat file upload, Cmd+K search, административный переход/AI usage, mobile main layout без горизонтального overflow, dark main/mobile. Исправлялись только неверные ожидания harness: archived composer disabled, а не отсутствует; KB save открывает saved editor; search имеет role=combobox; точные selectors/ожидания загрузки. Эти исправления не скрывают H2 и не являются изменением продукта.

После перезагрузки production deep link приложение пустое; дальнейшие каскадные таймауты первого browser script не посчитаны отдельными багами. Reconnect через HTTP/PG подтверждён, **browser reconnect через reload не принят**. Быстрое переключение с прямой навигацией на вложенные URL тоже не принято. Scope isolation подтверждён backend/PG tests; browser Memory probe после project→chat перехода не завершился — U1, не выдан за pass.

У synthetic alpha14 остаток бюджета зарезервирован через неизменённый BudgetLedger (лимиты не повышались). UI получил сохранённый `AI_USER_BUDGET_EXHAUSTED`; после пересоздания с AI flag=false — `AI_PAID_CALLS_DISABLED`. В обоих случаях read API проектов 200, но UI показывает общую непредвиденную ошибку/Retry — M1. Регистрация аналогично показывает общий отказ вместо объяснения закрытого доступа.

Mock AI disconnect после двух фрагментов завершился NDJSON `AI_ERROR` при HTTP 200; фрагменты доставлены. Сохранение partial в DB и restart/orphan recovery проверены полным PG reliability/restore suite, а также неизменёнными результатами [PR.5](alpha-verification.md). Реальный AI не проверялся.

**Ограничение web/search Alpha:** при денежном контроле запрос с внешними tools заканчивается `AI_PRICING_UNAVAILABLE`, поскольку их стоимость не настроена. На стенде получен error event, не реальный web search. Наличие опции в UI не означает доступность функции. До отдельной тарификации/приёмки внешние tools считать недоступными; пользовательский текст отказа требует M1.

## Дефекты и корректирующие подэтапы

| ID / уровень | Воспроизведение и последствия | Минимальное действие |
| --- | --- | --- |
| **H1 High** | `pytest tests/test_release_provider_cleanup.py`: настоящий Groq SDK с локальным httpx.MockTransport отдаёт фрагмент, затем ожидание; отменить consumer task. Задача завершилась, `Body.aclose` не вызван. `_stream_groq_deltas` не использует stream context/finalizer. Нарушена явная гарантия lifetime response при Stop/отмене; возможны удержание соединений и расходы после освобождения логического слота. Это наблюдение SDK/локального transport, не измерение утечки сокетов реального провайдера | **PR.6.1.1**: гарантированно закрывать SDK stream/response на success/error/cancel/GeneratorExit, сохранив неизвестные резервы. Проверить отмену во время IO и между chunks, failure/retry, оба provider adapters; не освобождать расходы без подтверждения |
| **H2 High** | Открыть `/`, войти, отправить сообщение: работает. Reload на `/chat/<id>` или открыть nested route напрямую: body пустой, console сообщает MIME text/html вместо module JS. `vite.config.ts` base='./' создаёт относительные asset URLs, Nginx SPA fallback возвращает index.html для `/chat/assets/...` | **PR.6.1.2**: согласовать root absolute base/assets routing и запретить SPA HTML для отсутствующих assets; production-image browser smoke на прямые chat/projects/knowledge/settings/admin routes, reload и reconnect |
| **M1 Medium** | Закрытая регистрация, бюджет и AI-off: backend отказывает правильно; UI предлагает «проверьте данные»/«непредвиденная ошибка»/Retry вместо причины. Повтор не открывает платный доступ | Сопоставить policy/auth codes с понятными сообщениями и осмысленным retryable. До исправления явно предупредить участников/операторов об ограничениях |
| **U1 Unknown** | Browser scoped Memory: после project/history перехода input/send remount, draft очищается/кнопка disabled; даже после ожидания URL/networkidle тест не завершился. Backend scope tests green | Изолированно уточнить route/store race против harness после H2; отдельная приёмка, не менять Memory scope ради прохождения |
| **L1 Low** | Vite сообщает main chunk >500 KiB | Perf debt; оценить на mobile/целевой сети, не менять бизнес-логику в этой приёмке |

Новых project-level Critical не доказано. Два Critical **advisories зависимостей** остаются отдельно и не переименованы в «устранённые». H1/H2 не исправлялись в PR.6.1. Публичные API/схема/production-конфигурация не изменены.

## Безопасность и build supply chain

Свежие проверки: HTTPS/mTLS 15 раздельных load certificates; Secure/HttpOnly cookies; закрытая регистрация; standard-user admin API 403, foreign conversation 404, неправильный CSRF 403, сторонний CORS origin без ACAO, public metrics 404. При recreate точно совпали все budget rows/reservations (33 резерва в проверенном snapshot), persistent hold сохранился, AI-off остался включён. Сохраняются неизвестные резервы; app spent/reserved точно равны сумме user rows, значения неотрицательны. Readiness и чтение не блокируются AI-off/hold.

Полный PG suite заново подтвердил restore, миграции, shared-object компенсацию, isolation, partial/orphan состояния и операторскую erasure-процедуру. Неизменившиеся PR.4/PR.5 результаты individual CRL revocation (включая old connections), private ports/forwarded trust, rotation/privacy, аварийного OCR timeout/kill, backup/rollback переиспользованы; новая проверка реального firewall/сертификатов или повтор всех PR.5 fault сценариев не заявляется.

Проверка текущих tracked файлов на PEM/token patterns (без чтения backend/data и dotenv) обнаружила только 61-символьную synthetic PEM-строку в `test_memory_safety.py`. Текущие новые source artifacts также проверены отдельно; реальные ключи/токены не обнаружены. Это не forensic audit всей Git history. Логовая privacy неизменённого formatter подтверждена PR.5 и полным observability suite; runtime тестовые credentials/CA keys не попадают в репозиторий.

Текущий полный npm audit: **18 advisories (11 moderate, 5 high, 2 critical)**, все затронутые packages — dev/build graph; production React Router patch PR.5 сохранён. Но это не достаточное основание игнорировать build risks:

| Зависимость / advisory | Фактическое применение / возможное влияние на артефакт | Защита и решение до Alpha |
| --- | --- | --- |
| **Vite 8.2.1, Critical**, [GHSA-p4f5-76q4-ffq7](https://github.com/advisories/GHSA-p4f5-76q4-ffq7) | Прямой dev dep, также через plugin-react/Vitest/mocker; компилирует production JS. Advisory касается network-exposed dev server; компрометация dev/build host могла бы подменить исходники/артефакты | На приёмке `vite build`, server не публикуется; существующий E2E config явно 127.0.0.1. Нельзя переносить этот вывод на произвольный CI. До Alpha выполнить целевой patch (например совместимая исправленная ветка 8.2.5+) с повтором tests/build/lint/production UI; **PR.6.1.3** |
| **cross-spawn 7.0.6, Critical**, [GHSA-ghv9-86vm-4v8m](https://github.com/advisories/GHSA-ghv9-86vm-4v8m) | Транзитивно ESLint 9.39.4. Command execution risk для Windows command/batch arguments; tools участвуют в release pipeline, поэтому Windows developer host может повлиять на результат | Проверенный builder Linux aarch64, этот Windows путь не исполнялся. Это не защита рабочего Windows CI. До Alpha целевой update до совместимого исправления 7.1.0+ и приёмка lock/toolchain; **PR.6.1.3** |
| Остальной dev graph: humanfs, typescript-eslint family, vitest/mocker, brace-expansion/minimatch, js-yaml, semver, source-map-js, undici, zod | File/glob/parser/HTTP risks при обработке недоверенных исходников/данных или открытых test servers. Dev-only отсутствие в final image не предотвращает компрометацию на стадии сборки | Только доверенный checkout, locked npm ci, изолированный Linux builder, frontend tests без сети, без реальных секретов. Риск в таком режиме условно Medium; подтвердить policy реального CI и целевые fixes, не выполнять массовый audit fix |

Готовый image содержит Nginx и dist, не Node/Vite/Vitest. Проверены конкретные ограниченные процессы, а не безопасность любой цепочки сборки. Обновления не выполнялись; два Critical не закрыты. До реального выпуска нужен PR.6.1.3 с адресным устранением либо отдельно согласованная, доказанная compensating policy реального CI — здесь она не утверждена. Необходимости major/архитектурного обновления в этой приёмке не исследовали.

## Воспроизведение

Нужны существующие venv/frontend node_modules/Playwright Chromium, Docker/Compose/OpenSSL; новые dependencies не устанавливать. TEST_ROOT — новый приватный каталог вне checkout, проект/порты свободны. `python3 backend/release_tests/prepare.py "$TEST_ROOT"` создаёт только synthetic configs/certificates. Затем:

1. `docker compose --env-file "$TEST_ROOT/test.env" -p velorian-pr61-acceptance -f docker-compose.yml -f "$TEST_ROOT/override.yaml" build` и `up -d postgres s3`.
2. После S3 ready той же командой `run --rm --no-deps backend python -c 'from app.documents.storage import S3FileStorage; s=S3FileStorage(); s.client.create_bucket(Bucket=s.bucket)'`.
3. `run --rm --no-deps backend python /app/release_seed.py > "$TEST_ROOT/seed.json"`, затем `up -d --wait --wait-timeout 120`.
4. `backend/.venv/bin/python backend/release_tests/load.py "$TEST_ROOT"`; `--resume` продолжает следующие сценарии без повторения измеренных волн. `node backend/release_tests/browser.cjs "$TEST_ROOT"` сохраняет основной failed reload-gate; `client_navigation.cjs` — независимая client navigation, не подмена failed gate. `browser_probe.cjs` отдельно воспроизводит H2. `faults.py` — ограниченные latency/failure сценарии.
5. Финансовая fixture `exhaust_budget.py` и read-only `state.py` исполняются через stdin `docker compose … exec -T backend python -`; это только fresh synthetic target. `error_browser.cjs "$TEST_ROOT" budget|off` проверяет сохранённый errorCode и видимую ошибку. Для off сначала меняется **только тестовый** env и backend пересоздаётся.
6. Полный PG suite — существующий integration compose на отдельных localhost 55439/59009 с project name `velorian-pr4-recovery`, затем `env -i PATH="$PATH" PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q --tb=short integration_tests` из backend. Restore test требует Docker access. Не обходить отсутствующую инфраструктуру SQLite/mock fallback.

Исходные сырые отчёты/измерения сохранены в приватном `/tmp/velorian-pr61-acceptance`; браузерные cookies, TLS keys и runtime dataset не включаются в Git. Все harness failures сначала отделялись от продукта; отсутствие pass/Unknown не подменяется догадкой.

## Checklist PR.6.2 — только после корректирующих подэтапов

- [ ] Закрыть H1/H2, повторить негативные регрессии/production browser gates и решить U1; пересмотреть общий go/no-go.
- [ ] Устранить два Critical build advisories целевым PR.6.1.3, принять реальную CI isolation/integrity/secret policy и сохранить проверенные image digests.
- [ ] Проверить целевой Linux host, Docker/OS versions, CPU/RAM/PID/tmp/disk quotas, запас диска и реальные объёмы 5–15 участников.
- [ ] Настроить согласованный DNS, доверенный TLS, client CA/serial roster и сроки CRL/cert; не применять тестовые certs.
- [ ] Проверить firewall/Docker rules **снаружи**, включая IPv6; только согласованный HTTPS ingress, без обходных backend/DB/metrics ports.
- [ ] Проверить private bucket/IAM, TLS/egress к S3 и фактические head/get/put/delete, quotas/versioning/retention.
- [ ] Проверить реальную доставку оператору, дежурство, external host-down detection, log rotation/persistence и свободное место.
- [ ] Выполнить offsite encrypted DB/S3 backup, verify и restore по [PR.4](recovery-and-consistency.md), измерить целевые RPO/RTO на реальных объёмах; сопоставить erasure journal.
- [ ] С отдельным разрешением проверить выбранные реальные AI providers, версии моделей, first delta/limits/ошибки — mock-измерения этого не доказывают.
- [ ] Сверить фактический provider usage/стоимость с events/reservations; согласовать явные дневные user/app budgets и prices; определить недоступные web/search tools.
- [ ] Проверить AI-off/recovery-hold на целевом persistent volume; не возобновлять paid calls по старому snapshot до сверки.
- [ ] Индивидуально выдать учётные записи и отдельные сертификаты; проверить отзыв **всех** устройств конкретного человека и уже открытых соединений, сохраняя данные.
- [ ] Перед migration/deployment — остановка всех старых writers, verified backup, точная schema/image compatibility, no automatic downgrade.
- [ ] После отдельно согласованного deployment — smoke UI/API/health/streams/Stop/reconnect/ownership/privacy/мониторинга и проверенный совместимый rollback.
- [ ] Допустить сначала **пять** приглашённых участников только после PR.6.2 go, наблюдать budgets/resources/ошибки и расширять группу по фактическим результатам.

PR.6.2 не начат; реальных тестировщиков и платных вызовов не было. Локальные показатели не являются характеристиками production-сервера. Успешный commit `test(alpha): verify release readiness` запрещён текущими High-блокерами.

После приёмки удалены оба собственных Compose-проекта, их сети/volumes и три тестовых image-тега; отсутствие project labels подтверждено. Временные CA/client keys, cookies, runtime configs и dataset удалены, обезличенные численные отчёты сохранены приватно. Рабочие ресурсы не затрагивались. Git HEAD остался `e78a1dfb1cd00827bb092f149afbc89a3b26d8bb`; index пустой, новые тесты/протокол оставлены для review без коммита успешной приёмки.
