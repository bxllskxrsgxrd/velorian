# PR.5 — протокол локальной приёмки

21 декабря 2026 года, PR.5 worktree поверх `603b0299c2c8dfa488ddf975e3ee133f56e22791`, ветка `feat/production-readiness`. Только синтетические пользователи/файлы, mock Groq transport, пустые реальные provider keys. Рабочая DB, `backend/data`, пользовательский `.env`, реальные сертификаты и production-инфраструктура не использовались. Это не нагрузочная приёмка и не подтверждение реального deployment.

## Проверенный состав

Отдельный проект `velorian-pr5-acceptance`: PostgreSQL 17, тестовый SeaweedFS, один backend/Uvicorn worker, Nginx/frontend с HTTPS и обязательным mTLS. Только `127.0.0.1:58443` публикуется на host. Отдельные проектные DB/recovery/log volumes, тестовые сертификаты и CRL вне checkout. Базовые образы закреплены digest. Реальные backend/frontend Docker-сборки и frontend production build прошли; затем финальные Docker healthchecks всех четырёх тестовых сервисов показали healthy.

Финальные image IDs при тестовой метке `pr5-candidate`:

- Backend: `sha256:fcba0228ec9a7f1a19638f652d3a022553e4fd30206722a5d1cc393d6705f6e5`.
- Frontend: `sha256:86d8e8f02a40ae89dbc82b7af1cfaba33fdd39dde849bf7b055a40bb15926b67`.

При реальном выпуске используется полный commit/tag и сохранённый проверенный артефакт; тестовая метка не является production-релизом.

## Результаты

| Сценарий | Наблюдение |
| --- | --- |
| `/health/live`, `/health/ready` через TLS | JSON 200, без SPA/моделей/адресов зависимостей |
| Недоступность PostgreSQL, затем S3 | Изолированная pause/unpause зависимости: ready 503 менее чем за 5s, live 200, после возврата ready 200 |
| `/metrics` с валидным client certificate | 404 снаружи; внутри backend — Prometheus с dependency/runtime/budget gauges |
| Прямой доступ и forwarded spoof | Backend/PostgreSQL не имеют published ports; Nginx заменяет клиентские headers; direct loopback-запрос к backend не получает доверия к подложным заголовкам |
| TLS и cookies | Без client certificate доступа нет; cookies приложения имеют Secure/HttpOnly; изоляция чужой KB даёт 404 |
| Streaming | Первая mock-дельта **0,279s**, без ожидания завершения 50s mock-потока |
| Reconnect/Stop | Snapshot с накопленным текстом, прежний run, без нового резерва; Stop завершает run как stopped |
| Stop во время файла | Реальный дочерний parser с контролируемой задержкой и sleep-grandchild; upload завершён успешно, stop **8,284s**; после запуска нет временного каталога |
| Restart активной генерации | Run становится interrupted, DB-бюджеты/резервы не обнуляются, сохранённый файл доступен; реальные AI-вызовы не отправлялись |
| Пересоздание backend | Hold и прежний JSONL сохраняются; даже с AI flag=true получен AI_RECOVERY_HOLD; чтение данных и readiness работают |
| Отзыв сертификата | CRL + reload: ранее открытый поток закрыт, действующая cookie не даёт доступ отозванному клиенту, новое TLS-соединение отвергнуто; второй участник доступен. Проверка **6,309s**, включая дополнительную паузу 1s после закрытия old worker |
| Операторский monitor | Реальные Docker stats/health и DB-метрики; synthetic recovery hold/unknown вызвали JSON-тревогу; такой же JSON получен локальным тестовым notifier |
| Постоянный proxy-журнал | Семь ротаций с принудительно низким порогом тем же rotation script: `.1` сохранён с тем же SHA-256 после пересоздания frontend, максимум active+5 файлов |
| Диагностическая privacy | Пароль, query-token, Cookie/X-Request-ID marker, mock prompt, содержимое файла, тестовые DB/S3/Auth secrets не обнаружены в persistent JSONL, Docker logs и metrics |
| Откат | Реальный backend из PR.4 `603b029…` собран через git archive, PR.5 → PR.4 → PR.5 на той же DB; проекты/файлы/бюджеты/hold сохранены, downgrade отсутствует. AI-off, пустые provider keys, текущий HTTPS-периметр |

Периметр доказывался для отдельных сертификатов; аппаратная неэкспортируемость ключей, реальная выдача/защита CA и внешний firewall не имитировались. Sleep-grandchild проверяет завершение группы процессов; он не выдаётся за нагрузочный тест настоящего OCR на больших документах. Readiness HeadBucket не доказывает все IAM-операции. Откат frontend на старую конфигурацию без mTLS не выполнялся и не разрешается этой проверкой.

## Backend-проверки

- TDD: первоначальные тесты показали AI-зависимость readiness, утечку произвольного route/request ID в диагностике и отсутствие production formatter; после реализации прошли. Проверены failure storage/live, startup flag, ограничение числа зависших probes.
- Первый полный изолированный backend-прогон: **666 passed за 37,81s**. Финальный review выявил изменение написания diagnostic ID при повторной обработке formatter (разные HTTP/worker ID). Добавлен failing regression, исправлена идемпотентность нормализации, затем по этой технической причине выполнен окончательный полный прогон: **668 passed за 38,85s**, без предупреждений. После него backend app-код не менялся; финальный образ собран/запущен healthy и privacy проверена повторно.
- Финальный профиль: **48 passed за 4,80s**: runtime health, notifier/monitor, observability, reconnect, Memory tasks, document limits. Включает дополнительный тест локального notifier. Следующая проверка корреляции ID также вошла в окончательный полный прогон; профильный набор без технической причины повторно не запускался.
- Shell/runtime-проверка сохранности proxy-журнала сначала выявила отсутствие постоянного файла, затем прошла после volume/rotation. При первом запуске Compose был выявлен конфликт динамического IP backend со статическим proxy IP; исправлен отдельным статическим backend IP, окончательный старт healthy. Privacy-тест исправлен на неизвестный `/api/` URL: обычный frontend URL штатно обрабатывает SPA fallback.
- Frontend после адресного patch React Router **7.18.5** (плюс совместимый transitive set-cookie-parser patch): **217 tests / 35 files passed за 31,00s** в Docker builder без сети. Production build прошёл; осталось предупреждение Vite о main chunk >500 KiB. Первоначальный npm audit сообщил 20 advisories; production audit после patch — **0**, полный dev/build набор — **18 (11 moderate, 5 high, 2 critical)**. Dev toolchain не обновлялся массово и отсутствует в готовом Nginx-образе. [Router route matching advisory](https://github.com/advisories/GHSA-x8j4-g9rr-8j87) учитывает browser mode; поэтому runtime patch включён в PR.5. Critical [Vite advisory](https://github.com/advisories/GHSA-p4f5-76q4-ffq7) относится к сетевому dev server, [cross-spawn advisory](https://github.com/advisories/GHSA-ghv9-86vm-4v8m) — к Windows; production-конфигурация не запускает эти режимы. Другие dev advisories остаются предметом отдельного toolchain update; scan не доказывает отсутствие всех OS/Python уязвимостей.
- Проверены `docker compose config -q`, новый генератор изолированной конфигурации, синтаксис операторских/test scripts, `git diff --check`. Адресные сценарии выполнялись отдельными acceptance scripts; **полный PostgreSQL/S3 integration suite не заявляется**.

## Воспроизведение

Нужны существующий backend venv с test-зависимостями, Docker/Compose и OpenSSL. Убедитесь, что имя проекта и порт 58443 свободны. Из корня checkout:

```bash
# TEST_ROOT — новый, ещё не существующий приватный каталог вне checkout.
python3 backend/alpha_tests/prepare.py "$TEST_ROOT"
docker compose --env-file "$TEST_ROOT/test.env" -p velorian-pr5-acceptance -f docker-compose.yml -f "$TEST_ROOT/override.yaml" config -q
docker compose --env-file "$TEST_ROOT/test.env" -p velorian-pr5-acceptance -f docker-compose.yml -f "$TEST_ROOT/override.yaml" build
docker compose --env-file "$TEST_ROOT/test.env" -p velorian-pr5-acceptance -f docker-compose.yml -f "$TEST_ROOT/override.yaml" up -d postgres s3
# После готовности S3 создать только тестовый bucket:
docker compose --env-file "$TEST_ROOT/test.env" -p velorian-pr5-acceptance -f docker-compose.yml -f "$TEST_ROOT/override.yaml" run --rm --no-deps backend python -c 'from app.documents.storage import S3FileStorage; s=S3FileStorage(); s.client.create_bucket(Bucket=s.bucket)'
docker compose --env-file "$TEST_ROOT/test.env" -p velorian-pr5-acceptance -f docker-compose.yml -f "$TEST_ROOT/override.yaml" up -d --wait --wait-timeout 120
backend/.venv/bin/python backend/alpha_tests/run_acceptance.py "$TEST_ROOT"
backend/.venv/bin/python backend/alpha_tests/check_logs.py "$TEST_ROOT"
backend/.venv/bin/python backend/alpha_tests/check_privacy.py "$TEST_ROOT"
```

S3 startup/bucket readiness могут потребовать короткого ожидания; CLI не использует production fallback. `run_acceptance` изменяет только тестовый project, отзывает Alice certificate и оставляет hold. Для повторной независимой полной попытки нужны новые targets/сертификаты; не снимайте рабочий hold ради теста.

Для rollback предварительно экспортируйте `git archive 603b0299c2c8dfa488ddf975e3ee133f56e22791 backend` в отдельный временный каталог, соберите его backend как `velorian-backend:pr4-rollback-test`, затем вызовите `backend/.venv/bin/python backend/alpha_tests/rollback.py "$TEST_ROOT"`. Фикстура mount и mock-клиент существуют только в test override; production Dockerfile копирует только `app`, не `alpha_tests`.

Очистка **только собственного тестового проекта**: остановить его через те же `--env-file/-p/-f` с `down --volumes --remove-orphans`, проверить отсутствие его container/network/volume labels, затем удалить принадлежащие тесту каталоги сертификатов/данных и тестовые теги образов. Этот `--volumes` запрещён в инструкции реального выпуска.

## Пределы подтверждения

Реальные DNS/TLS/CRL lifecycle, host firewall/IPv6, приватный S3/IAM, защищённое хранение и доставка уведомлений реальному оператору, offsite backups и эксплуатационная ёмкость требуют проверки до запуска Alpha. Systemd templates подготовлены, не установлены. Локальный notifier только записал JSON в приватный тестовый файл; внешних сообщений не было. Мониторинг на том же host не подтверждает обнаружение его полного отказа. Требования/действия описаны в [операторской инструкции](alpha-operations.md); PR.6 не начинался.

После приёмки удалены контейнеры, сети, четыре named volumes и четыре тестовых image-тега собственного проекта; отсутствие его Docker labels подтверждено. Временные тестовые сертификаты/ключи и экспорт PR.4 удалены. Постоянные рабочие ресурсы не затрагивались.
