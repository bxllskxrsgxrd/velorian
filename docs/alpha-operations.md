# PR.5 — эксплуатация закрытой Alpha

Область: один Linux-host с Docker Engine/Compose, один backend-процесс и один экземпляр каждого сервиса. Production не развёртывался. Приёмка на синтетическом локальном стенде описана в [протоколе](alpha-verification.md); нагрузочная приёмка PR.6 ещё не выполнялась.

## Состав и подготовка

PostgreSQL 17 — на внутренней сети `database`, backend — также на сети `edge`, Nginx/frontend — только на `edge`. В Compose нет публикации портов backend/PostgreSQL. S3 — существующее приватное S3-совместимое хранилище, без публичных ACL/bucket listing; restrict credentials одним bucket и доступом приложения/оператора. Для readiness нужны `HeadBucket`/соответствующее разрешение listing. Локальный SeaweedFS существует **только** в тестовом override, не добавлен в production.

Исходный ориентир сервера — Linux, 4 vCPU, 8 GiB RAM, SSD с запасом минимум 2× DB+S3-копия и временными файлами; уточнить на репрезентативных объёмах в PR.6. Это не подтверждённая ёмкость для 15 одновременных запросов. Backend ограничен 2 CPU/2 GiB/128 PID, обработчик — прежними PR.3 лимитами; `/tmp` — отдельный tmpfs 256 MiB. Проверяйте host RAM/swap, Docker filesystem и квоты внешнего S3. Docker daemon доступен только доверенным операторам; членство в docker-группе фактически даёт root. Socket не монтируется в приложение.

Подготовьте приватный env-файл вне checkout по `.env.production.example`, права 0600. Оставьте AI выключенным до согласования обязательных бюджетов и всех цен: денежных лимитов по умолчанию нет. `GROQ_API_KEY` может отсутствовать, сохранённые данные и readiness от AI не зависят. CORS — точный HTTPS origin с портом. Не выводите `docker compose config` без `-q`, полный inspect/environment, секреты и dump в журнал.

Выберите свободную подсеть; `ALPHA_PROXY_IP` и `ALPHA_BACKEND_IP` — разные адреса внутри `ALPHA_EDGE_SUBNET`. Uvicorn доверяет только **точному IP Nginx**, не всей сети, `*` или входящему клиенту. Nginx заменяет forwarded-заголовки, удаляет `Forwarded`. Контейнеры не масштабировать; `--workers 1` задан явно, development reload выключен. Проверяйте host firewall/IPv6 и Docker rules извне до открытия Alpha.

## HTTPS и индивидуальный периметр

Nginx завершает HTTPS и требует клиентский сертификат выделенного Alpha CA. Каталог `ALPHA_TLS_DIR` монтируется read-only и содержит только `server.crt`, `server.key`, `clients-ca.crt`, `clients.crl`. Ключ серверного сертификата — приватный; ключ CA и приватные ключи участников **никогда** не монтируются в приложение/proxy. Серверный сертификат должен быть действителен для согласованного имени и доверен клиентам; реальные домен/сертификаты в PR.5 не создавались. Тестовые сертификаты из `alpha_tests/prepare.py` не пригодны для production.

Каждому участнику выдаётся отдельная пара сертификат/ключ, желательно неэкспортируемый ключ на управляемом устройстве. В защищённом журнале CA сопоставьте opaque ID участника и все выданные ему serial. Общий сертификат, VPN или общий пароль не заменяют этот механизм. Сертификат даёт доступ к периметру; приложение по-прежнему проверяет собственный аккаунт и владельца данных. Передача чужого сертификата/ключа другому человеку находится вне гарантии индивидуального отзыва — запрещена политикой доступа.

Клиентская проверка обязательна для всех публичных маршрутов, включая health. `/metrics` возвращает 404 и с валидным сертификатом. Health возвращает только JSON `status`, без адресов, имён моделей и подробностей отказа. У Nginx есть дополнительный HTTP listener **только на container loopback** для Docker healthcheck; на host он не публикуется. HTTP снаружи не обслуживается; TLS 1.2/1.3, Secure cookies обязательны, HSTS включён. По умолчанию публикация HTTPS ограничена host loopback `127.0.0.1:8443`; реальный внешний интерфейс и firewall оператор настраивает отдельно.

### Временно отключить участника

1. Найдите **все** выданные участнику сертификаты/устройства. Отзовите их в существующем журнале выделенного CA. Например, для CA на OpenSSL: `openssl ca -config "$CA_CONFIG" -revoke "$CLIENT_CERT"`, затем `openssl ca -config "$CA_CONFIG" -gencrl -out "$NEW_CRL"`. Срок CRL должен покрывать эксплуатационный период; обновляйте до истечения, также при каждом отзыве.
2. Проверьте issuer/подпись/nextUpdate новой CRL по доверенному CA. Атомарно замените файл `clients.crl` **внутри** смонтированного каталога на том же filesystem. Не заменяйте сам bind-mounted каталог; не публикуйте ключ CA.
3. Выполните `docker compose … exec -T frontend nginx -t`, затем `docker compose … exec -T frontend nginx -s reload`. Убедитесь в успешном reload. TLS sessions/tickets отключены; старые workers и их долгие соединения завершаются максимум через `worker_shutdown_timeout 5s` после reload. Это затронет потоки остальных участников: они делают штатный reconnect, без повторного запуска генерации.
4. Проверьте отказ отозванному сертификату на новом соединении **и** на ранее открытом соединении с действующей cookie; другой участник должен сохранить доступ. Не объявляйте блокировку подтверждённой до этих проверок. Если reload/проверка не удалась — закройте ingress или остановите frontend целиком до исправления.

Аккаунт, его данные, Memory и бюджеты сохраняются. Удаление аккаунта для временной блокировки не требуется. Индивидуальный отзыв JWT внутри приложения по-прежнему отсутствует; гарантия действует только при закрытом прямом доступе к backend и соблюдении выдачи сертификатов. Отдельно исключите любые обходные туннели/альтернативные ingress. Активная серверная генерация после потери подписчика может продолжаться до Stop/таймаута; при компрометации дополнительно примените аварийный запрет AI.

Nginx передаёт потоковые ответы по HTTP/1.1 с `proxy_buffering off`, без cache и `proxy_next_upstream` повторов. Read/send timeout 650s больше фиксированного общего лимита генерации 600s (first chunk 180s, idle 120s). Request buffering остаётся включённым для загрузок; proxy body cap 26 MiB согласован с прежними 25 MiB суммарных файлов плюс multipart overhead, 10 MiB на файл и максимум 10 файлов. Лимиты этой Compose-конфигурации заданы совместно; увеличивать один из них отдельно нельзя.

## Версионированный выпуск

Ниже `ENV_FILE` — явный приватный путь, `APP_REVISION` в нём — полный commit чистого checkout. Выполнять из корня соответствующего checkout, без одновременных старых writers. Пример имени проекта `velorian-alpha` должен оставаться постоянным, чтобы сохранялись volumes.

```bash
git status --porcelain
APP_REVISION="$(git rev-parse HEAD)"
# Значение должно совпадать с APP_REVISION в явном ENV_FILE.
docker compose --env-file "$ENV_FILE" -p velorian-alpha config -q
docker compose --env-file "$ENV_FILE" -p velorian-alpha build
docker image inspect --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "velorian-backend:$APP_REVISION" "velorian-frontend:$APP_REVISION"
```

Сохраните оба образа по неизменяемым digest/image ID в утверждённом хранилище артефактов. При работе без registry используйте `docker image save --output "$PRIVATE_IMAGE_ARCHIVE" …`, сохраните контрольную сумму и ограничьте доступ. Не перезаписывайте тег другой сборкой. Базовые образы закреплены digest, frontend использует lockfile; системные apt-пакеты и часть транзитивных pip-зависимостей не полностью зафиксированы. Повторная сборка того же исходника не обещает идентичные байты — запуск/откат выполняется именно сохранённым проверенным артефактом.

До миграций закройте ingress/новые записи, дождитесь/остановите фоновые операции и выполните [согласованный DB/S3 backup и verify PR.4](recovery-and-consistency.md). Не считайте один pg_dump достаточным. Сохраните прежние образы/совместимую конфигурацию и точный список schema_migrations. Не используйте `down -v` при выпуске.

```bash
docker compose --env-file "$ENV_FILE" -p velorian-alpha stop frontend backend
docker compose --env-file "$ENV_FILE" -p velorian-alpha run --rm --no-deps backend python -c 'from app.core.config import settings; settings.validate_production(); settings.validate_ai_controls(); settings.validate_file_limits(); settings.validate_generation_timeouts(); print("configuration valid")'
docker compose --env-file "$ENV_FILE" -p velorian-alpha up -d --no-build --wait --wait-timeout 180
```

Проверка конфигурации не применяет миграции. Startup выбранной версии штатно выполняет миграции, затем recovery незавершённых GenerationRun/Memory receipts, затем отмечает initialization ready. До внешнего открытия проверьте версии, Docker health, auth/Secure cookies, чтение своего/отказ чужого файла, streaming и Stop/reconnect, приватные metrics, журналы и операторское уведомление. Проверьте hold на том же постоянном volume: не снимайте его автоматически.

Для плановой остановки: закройте ingress, затем `stop frontend backend`, после завершения writers — PostgreSQL при необходимости. Restart policy перезапускает **вышедший** процесс; unhealthy сам по себе не перезапускает контейнер. Автоматического restart по плохой readiness нет: он мог бы ухудшить состояние файлов/резервов. Отказ `--wait` не означает автоматического отката.

### Совместимый откат

Остановите writers; оставьте AI выключенным, а при старом коде — дополнительно запретите egress/уберите provider credentials. Сопоставьте фактическую схему/миграции с **проверенной** предыдущей версией. Если совместимость не подтверждена, старый backend не запускать; следовать восстановлению PR.4 в новый target. Откат DDL или удаление migration marker не выполняются.

Выберите сохранённые предыдущие образы и относящуюся к ним конфигурацию в отдельном проверенном checkout/артефакте без переключения активной ветки; сохраните имена проекта, volumes, периметр и recovery hold. Используйте `up --no-build`, проверьте health/данные/изоляцию и бюджеты. В PR.5 проверен настоящий переход backend PR.5 → PR.4 (`603b029…`) → PR.5 при той же схеме, текущем HTTPS-периметре и выключенном AI; это не доказывает совместимость произвольной старой версии. Предыдущий образ PR.4 ещё не имеет нового Docker healthcheck/log formatter — для реального отката нужны сохранённый проверенный override и закрытый ingress до приёмки.

## Завершение, процессы и временные данные

Docker `init: true` backend собирает осиротевших потомков. Uvicorn получает SIGTERM и до 35s дожидается HTTP-запросов; затем отменяет незавершённые HTTP-задачи. Lifespan снимает initialized, отменяет GenerationRun и даёт до 25s на штатную финализацию, завершает Memory manager с прежним консервативным протоколом, останавливает trash cleanup и дожидается отложенного usage. Суммарный Docker stop grace — 90s. Это окно для штатного завершения, не гарантия ограниченного времени произвольного kernel/SQL/S3 отказа.

Файловый обработчик сохраняет PR.3: ограниченное время, POSIX-группа, остановка группы включая OCR, ожидание процесса, затем удаление каталога и освобождение слота. SQL/SDK-поток удерживает владение до реального завершения. При hard stop после 90s Docker завершит все процессы контейнера; DB может откатить разорванную транзакцию либо commit останется неоднозначным. Не освобождайте денежные резервы вслепую. На следующем запуске незавершённые GenerationRun/Memory receipts становятся interrupted; нет автоматической переотправки AI или сброса бюджетов. Очередь Memory не durable; это прежнее ограничение.

`/tmp` backend — tmpfs контейнера: после полной остановки/пересоздания остатки исчезают, постоянные пользовательские данные туда не размещаются. Для запуска вне Compose безопасная ручная очистка: закрыть ingress, остановить **все** процессы старого backend, дочерние parser/OCR и подтвердить отсутствие живых writers; проверить владельца и точные пути временных `velorian-processing-*` в выделенном TMPDIR, затем удалить только подтверждённые каталоги. Не применять `rm -rf /tmp/*`, возраст как единственный критерий или live orphan-reaper. Ничего из `backend/data`, S3 и persistent volumes такой очисткой не удаляется.

## Диагностика, журналы и уведомления

`/health/live` — процесс/event loop, `/health/ready` — initialization + отдельный короткий DB probe + S3 HeadBucket (в development — доступность local storage). Нет AI-вызова. Внешний ответ — status; DB/SDK details приватны. Readiness имеет deadline 3s, не более одного набора проверок в процессе; при зависшем DNS/kernel старая проверка удерживает слот, новые не накапливаются. DB probe — отдельные NullPool-соединения с короткими connect/statement/lock сроками; S3 — одна попытка connect/read по 1s. Смена DNS/сети всё ещё требует host-проверки. Readiness не подтверждает права на все S3 read/write/delete и внешнюю AI-доступность.

Оператор читает `/metrics` только на backend loopback через `docker compose … exec -T backend python …` или утверждённый приватный маршрут. Не публикуйте порт 8000 и не добавляйте proxy-исключение для metrics. Метрики включают HTTP status/latency по шаблону маршрута, зависимости, initialization, активные генерации/файлы, active/queued Memory, расходы/резерв текущих UTC-суток в units=1e-8 USD, состояния **всех** резервов, unknown/legacy блокировку, recovery hold и счётчики структурированных событий по level/event. Process metrics включены существующим prometheus-client. Метрики процесса сбрасываются при рестарте; DB-бюджеты — нет. Пользовательских label/текстов нет, неизвестные URL попадают в `unmatched`. При отказе DB суммы могут быть последним snapshot: смотрите dependency status, не трактуйте старые суммы как разрешение расходов.

Обязательные события: HTTP 5xx/APPLICATION_ERROR, AI/provider errors и policy/limit отказы, FILE_PROCESSING_* отказы, STORAGE_COMPENSATION_RETAINED/FAILED, DB driver exception types, GENERATION_INTERRUPTED/SHUTDOWN, MEMORY_JOB_FAILED/SKIPPED. JSONL `/app/logs/observability.jsonl` сохраняется в `diagnostic_logs`, ротация 10 MiB × active+5. Production formatter исключает raw library messages/tracebacks/SQL parameters, сообщения/файлы/пароли/cookie/query и raw provider fields; correlation ID псевдонимизируется, API/idempotency не меняются. Обобщённые library записи сохраняют logger/level/exception type; подробный root cause при необходимости воспроизводят изолированно, без включения debug production.

Nginx пишет только status/method/duration/bytes, без URI/query/client-certificate subjects/cookies. Журнал `/var/log/velorian/proxy.jsonl` — volume `proxy_logs`, active+5 файлов; существующий BusyBox-script проверяет 10 MiB каждые 5s, переименовывает и делает Nginx reopen. Возможен прирост за 5s между проверками; мониторинг диска остаётся обязательным. Не запускайте ручную параллельную ротацию. Ошибка ротации завершает proxy, вместо тихого бесконечного роста. Docker stdout ограничен 10 MiB × 5 на сервис, но удаляется с контейнером; постоянные JSONL не зависят от него. PostgreSQL штатные container logs также ротируются Docker; перед пересозданием/инцидентом сохраняйте нужный период в защищённый журнал оператора, не включайте SQL statement logging с пользовательскими параметрами.

Однократная локальная проверка:

```bash
python3 scripts/alpha-check.py --project velorian-alpha --compose "$COMPOSE_FILE" --env-file "$ENV_FILE" --state "$PRIVATE_CHECK_STATE" --notify "$LOCAL_NOTIFY_EXECUTABLE"
```

Скрипт не печатает environment/inspect/raw logs. Проверяет readiness, контейнеры, Docker CPU/RAM, заполненность host filesystem состояния и backend log/tmp/recovery, очередь, бюджеты и неоднозначные резервы. На >=80% CPU одного ядра/RAM container limit/disk/app budget, Memory queue >=24, новых warning/error событиях, hold, unknown, unhealthy — JSON-уведомление. `--notify` — утверждённый локальный executable, принимает **только безопасный отчёт JSON по stdin**, timeout 10s; код 0 подтверждает передачу вашему существующему приватному каналу. Сам канал и получение человеком надо проверить отдельно. Без hook есть stderr/nonzero, но **не подтверждённая доставка оператору**. Exit 0 — нормальное состояние, 1 — обнаружен инцидент, 2 — ошибка probe/state/доставки; при failed delivery baseline событий не продвигается. Перезапуск процесса учитывается при расчёте дельты ошибок.

Шаблоны `scripts/systemd/velorian-alpha-check.{service,timer}` используют существующий host systemd, не устанавливаются автоматически. Оператор подставляет реальные пути/пользователя, создаёт приватное state directory и существующий notifier, проверяет их вручную и только затем включает timer. Обычный интервал — 60s, запуск без наложения; возможна задержка при таймаутах/недоступном Docker. Отдельная система мониторинга и внешние сервисы не добавлялись. Docker daemon/host outage невозможно надёжно обнаружить тем же сломанным host: внешнее наблюдение и дежурный оператор — требования реального запуска. Следите отдельно за истечением server/client сертификатов и CRL, квотами S3 и backup storage.

При NOT_READY проверьте приватные dependency gauges и состояние PostgreSQL/S3, не открывайте ingress и не перезапускайте все сервисы циклом. При новых file/provider/DB ошибках найдите event/error_code и корреляцию, без выгрузки содержимого пользователя. При расходах >=80% согласуйте дальнейшую работу; при исчерпании лимит уже запрещает новые попытки. При неизвестной стоимости — сохраняйте резервы и сверяйте внешние usage. Аварийный AI-off: создайте постоянный hold на **том же** recovery volume из PR.4 (без его удаления), новые вызовы сразу запрещаются; для остановки уже отправленных — прекратите backend/egress, учитывая возможность продолжения биллинга у провайдера. Штатный env-off требует пересоздания backend; простое редактирование env не меняет живой процесс.

## Требования перед реальным открытием

Проверить реальный TLS/DNS, доверие и импорт client keys, корректный CRL lifecycle/отзыв всех устройств, firewall/IPv6 и отсутствие альтернативного ingress, приватные DB/S3 и минимальные IAM-права. Проверить доставку оператору, host log retention/диск/квоты, ежедневный offsite backup/restore PR.4, репрезентативные размеры файлов/нагрузку PR.6 и запас grace/RAM. Настроить согласованные денежные лимиты/цены и операторское дежурство. Ни покупка сервисов, ни эти production-настройки в PR.5 не выполнялись.

Использованные upstream-контракты: [Nginx TLS/CRL](https://nginx.org/en/docs/http/ngx_http_ssl_module.html), [Nginx proxy buffering/timeouts/retry](https://nginx.org/en/docs/http/ngx_http_proxy_module.html), [Compose services](https://docs.docker.com/reference/compose-file/services/). Реальные гарантии этого этапа ограничены записанной локальной приёмкой.

Production npm audit после адресного patch React Router 7.18.5: 0 advisories на дату приёмки. Dev/build audit сохраняет 18 advisories (в том числе Vite/cross-spawn critical); toolchain обновляется отдельным контролируемым изменением. Не запускать dev server/Vitest UI с сетевым доступом и не подавать недоверенные исходники в сборку. Готовый Nginx-образ не содержит Node/Vite/Vitest. Это ограничение не является заявлением об отсутствии всех уязвимостей образов/ОС.
