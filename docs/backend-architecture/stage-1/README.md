# Этап 1. Исходные контракты backend Velorian

Базовая версия — `3dd59d866ee4e4865a94df3e7319bd66337f4449`, исходный HEAD ветки `refactor/backend-architecture`. Проверки выполнены 14 декабря 2026 года. Для переноса маршрутов на этапе 2 зафиксированы два эталона.

- [OpenAPI 3.1.0](openapi.json) — полный вывод `app.openapi()`: 45 путей, 60 операций и 18 схем. Включает методы, имена параметров, их обязательность, значения по умолчанию, ограничения, типы запросов и объявленные ответы.
- [Восемь HTTP-ответов](http-examples.json) — фактические ответы FastAPI TestClient на временной SQLite с тестовым `FakeGroq`. Один пользователь создал диалог, отправил «Поздоровайся», повторил запрос с тем же `X-Request-ID`, прочитал результат, переподключился и удалил диалог. Идентификаторы заменены одинаковыми метками во всех ответах, время — меткой `<timestamp>`. В примерах каждую строку NDJSON представляет элемент массива, пустое HTTP-тело обозначено `null`.

### Результаты существующих тестов

| Набор | Результат | Код выхода |
|---|---|---|
| Весь backend, Python 3.14.6 / pytest 9.1.1 | 173 прошли, 2 упали из 175 за 9,75 с | 1 |
| Повтор только двух упавших backend-тестов в новом процессе | Те же 2 падения за 0,19 с | 1 |
| Клиентский API, Node.js 24.18.0 / Vitest 4.1.10 | 7 из 7 прошли за 0,888 с | 0 |

Команды из каталога `backend/`. Фикстуры используют временную БД, каталог вложений и журнал событий. Прогон использовал установленное окружение с FastAPI 0.140.13, Pydantic 2.13.4 и SQLAlchemy 2.0.52.

```sh
export PYTHON_DOTENV_DISABLED=1 GEMINI_API_KEY='' FILE_STORAGE_DRIVER=local
.venv/bin/python -m pytest -q --tb=line --disable-warnings
.venv/bin/python -m pytest -q --tb=line -p no:cacheprovider --show-capture=no \
  tests/test_api.py::test_chat_context_builder_limits_history_by_total_context_budget \
  tests/test_groq_diagnostics.py::test_detailed_diagnostics_are_disabled_outside_development
```

Команда из `frontend/` — `npm test -- src/api/chatApi.test.ts`. Этот набор проверяет NDJSON, разрезанный между сетевыми пакетами, заголовки изменения данных, форму поиска, переподключение, Stop и получение вложений. [Клиентские тесты](../../../frontend/src/api/chatApi.test.ts)

**Два исходных падения**

1. `test_chat_context_builder_limits_history_by_total_context_budget` ожидает увидеть в последнем запросе провайдеру сообщения «CCCC», «Привет, мир!» и «DD». При бюджете 225 токенов итоговый контекст со сводкой занимает 260, и последний HTTP-запрос возвращает `413 CONTEXT_TOO_LARGE`. В записанных вызовах провайдера остаётся более ранняя история. [Тест бюджета контекста](../../../backend/tests/test_api.py)
2. `test_detailed_diagnostics_are_disabled_outside_development` ожидает пустой журнал в тестовом сценарии с настройкой production. Проверка отсутствия исходного текста исключения проходит. Проверка пустого журнала падает из-за структурированного события `GROQ_API_ERROR` в логгере `velorian.observability`. [Тест диагностики](../../../backend/tests/test_groq_diagnostics.py) · [Запись события](../../../backend/app/providers/groq_diagnostics.py)

### HTTP-контракты для переноса маршрутов

Схема OpenAPI отражает декларации FastAPI. Для ряда успешных ответов схема тела пустая. В частности, для запуска генерации объявлен JSON, хотя обработчик отдаёт NDJSON. Для удаления диалога объявлен успех 200, фактический ответ — 204 с пустым телом. При сравнении важны и схема, и поведение клиента.

| Операция под `/api` | Фактический результат |
|---|---|
| `GET /auth/csrf` | 200, `{csrfToken}` и читаемая cookie `velorian_csrf`. Для POST, PUT, PATCH и DELETE под `/api` значение `X-CSRF-Token` должно совпасть с cookie. При отказе — 403 `CSRF_INVALID`. |
| `POST /auth/register`, `POST /auth/login` | 200, `{user, csrfToken}`. Поля пользователя — `id, email, login, role`. Обе операции обновляют CSRF-токен и выдают HttpOnly-cookie `velorian_session` с `Path=/` и `SameSite=lax`. Флаг Secure зависит от конфигурации. |
| `GET /auth/me`, `POST /auth/logout` | Чтение возвращает `{user}`, отсутствие сессии — 401 `AUTH_REQUIRED`, недействительная сессия — 401 `INVALID_SESSION`. Выход возвращает 200 `{"ok":true}` и удаляет обе cookie. |
| `GET /conversations`, `GET /conversations/trash` | 200, `{conversations:[…]}`. Первый список содержит активные диалоги владельца по убыванию `updatedAt`, второй — удалённые по убыванию `deletedAt`. Статический путь `/trash` должен попадать в обработчик корзины. |
| `POST /conversations`, `PATCH /conversations/{id}`, `GET /conversations/{id}` | 200, `{conversation}` с `id, title, createdAt, updatedAt, deletedAt`. Чтение добавляет `messages` по времени создания. Чужой или перемещённый в корзину диалог при обычном чтении даёт 404 `CONVERSATION_NOT_FOUND`. |
| `DELETE /conversations/{id}`, `POST /conversations/trash/{id}/restore` | Перемещение в корзину — 204. Восстановление — 200 с `conversation.deletedAt = null`. Для активного диалога восстановление возвращает 409 `CONVERSATION_NOT_DELETED`. |
| `DELETE /conversations/trash`, `DELETE /conversations/trash/{id}` | Окончательное удаление — 204 с пустым телом. При удалении исходного чата ранее сохранённый файл базы знаний остаётся доступен. |

Ошибки приложения приходят в виде `{"error":{"code":"…","message":"…","request_id":"…"}}`. Поле `details` опционально. Ошибки валидации входа и регистрации могут включать `details.fieldErrors`. В проверенных ответах `X-Request-ID` повторяет идентификатор HTTP-запроса, при его отсутствии middleware создаёт идентификатор. При переносе авторизации и CRUD значимы также проверки владельца и события активности. [Маршруты и сериализация](../../../backend/app/main.py) · [CSRF](../../../backend/app/auth/csrf.py) · [Тесты API](../../../backend/tests/test_api.py) · [Тесты событий](../../../backend/tests/test_observability.py)

### Поток генерации

`POST /api/conversations/{conversation_id}/stream` принимает поля формы `prompt`, `web_search`, `search_mode` (`none | web | knowledge`), `model_id`, `retry_message_id`, `edit_message_id` и повторяемое поле `files`. Одновременные retry и edit возвращают 422 `INVALID_MESSAGE_ACTION`. При подготовке запроса возможна обычная JSON-ошибка, например 413 `CONTEXT_TOO_LARGE`. После открытия потока HTTP-статус остаётся 200, ошибки передаются событиями. Сообщения кодируются в UTF-8 по одному JSON-объекту на строку. Заголовки — `Content-Type: application/x-ndjson`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`.

| Событие | Поля после `type` и смысл |
|---|---|
| `meta` | Первое событие POST. `conversationId, conversationTitle, userMessage, assistantMessageId, generationRunId, requestId` связывают поток с уже сохранёнными сообщениями. |
| `delta` | `content` содержит добавляемый фрагмент. Живая задача добавляет `generationRunId` и увеличивает `sequence` на единицу с первой дельты. |
| `done` | `messageId, message` описывают сохранённый ответ. У живой задачи есть `sequence, generationRunId`. Повтор POST после завершения возвращает `meta → done`, и эти два дополнительных поля у сохранённого `done` отсутствуют. |
| `error` | `code, message, requestId`, у живой задачи также `sequence, generationRunId`. При таймаутах различаются `AI_FIRST_CHUNK_TIMEOUT`, `AI_STREAM_IDLE_TIMEOUT` и `AI_GENERATION_TIMEOUT`. |
| `snapshot` | `generationRunId, assistantMessageId, sequence, status, content, errorCode, requestId`. Содержит весь накопленный текст. На переподключении к завершённому запуску добавляется `message`. Снимок заменяет накопленный текст клиента, в том числе при переполнении очереди подписчика. |

- `GET /api/conversations/{conversation_id}/generation` возвращает `{generation: null}` либо состояние запуска для последнего пользовательского сообщения активной ветки. `GET /api/generation-runs/{run_id}` требует query-параметр `conversation_id` и принимает необязательный `assistant_message_id`. В объекте состояния ID запуска называется `runId`.
- `GET /api/generation-runs/{run_id}/stream` требует оба query-параметра. Для живой задачи первым приходит снимок, затем новые события. После завершения приходит один снимок. Когда менеджер уже освободил состояние запуска, снимок читается из БД с `sequence: 0`, как в сохранённом примере. У неподходящего владельца или привязки — 404 `GENERATION_NOT_FOUND`, у неактивной соседней ветки — 409 `GENERATION_BRANCH_INACTIVE`.
- Закрытие подписки оставляет запущенную фоновую задачу работать. Несколько подписчиков могут слушать один запуск. `POST /api/messages/{message_id}/stop-generation` останавливает запуск пользователя и возвращает `{generation:{id,status,messageId}}`. Stop после завершения возвращает сохранённый результат.
- Последовательная повторная доставка с тем же `X-Request-ID` для того же пользователя и диалога оставляет два сообщения, одну запись запуска, один вызов чат-провайдера и одну запись использования чата. Этот ключ в другом диалоге того же пользователя даёт 409 `GENERATION_IDEMPOTENCY_CONFLICT`. Конфликт с активной генерацией в той же ветке — 409 `GENERATION_ALREADY_ACTIVE`. Независимые чаты и соседние ветки могут генерировать параллельно. [Тесты независимых генераций](../../../backend/tests/test_independent_generations.py)

### Состояния в БД

| Исходное состояние `GenerationRun` | Допустимые новые состояния | Состояние сообщения ассистента |
|---|---|---|
| `queued` | `running`, `failed`, `stopped`, `interrupted` | Сообщение создано со статусом `streaming`. |
| `running` | `completed`, `failed`, `stopped`, `interrupted` | `streaming`, частичный ответ периодически сохраняется. |
| `completed` | Терминальное | `done`, окончательный ответ. |
| `failed` | Терминальное | `error` с кодом и частичным текстом либо сообщением об ошибке. |
| `stopped` | Терминальное | `cancelled`, сохранён частичный текст. |
| `interrupted` | Терминальное | `cancelled`. При восстановлении после перезапуска остаётся последний сохранённый текст. |

При финализации чата переход запуска и обновление сообщения фиксируются одной транзакцией. Повтор той же финализации идемпотентен. При конкурирующих исходах сохраняется первый зафиксированный результат, в том числе при Stop после записи успешного ответа. Менеджер задач и подписки рассчитаны на один процесс backend. При старте оставшиеся в БД активные запуски переходят в `interrupted`. [Переходы и восстановление](../../../backend/app/generation/generation_runs.py) · [Тесты переходов](../../../backend/tests/test_generation_runs.py)

### Сравнение на этапе 2

Из каталога `backend/` следующая команда сравнивает опубликованную схему со снимком без запуска сервера. При расхождении завершается с кодом 1.

```sh
PYTHON_DOTENV_DISABLED=1 APP_ENV=test DATABASE_URL=sqlite:///:memory: GROQ_API_KEY='' GEMINI_API_KEY='' .venv/bin/python - <<'PY'
import json
from pathlib import Path
from app.main import app

baseline = Path("../docs/backend-architecture/stage-1/openapi.json")
assert app.openapi() == json.loads(baseline.read_text(encoding="utf-8")), "OpenAPI differs"
PY
```

Исходной точки достаточно для переноса авторизации и CRUD. Критерий сравнения — те же HTTP-ответы, cookies, порядок разрешения путей и события активности, семь успешных клиентских тестов и отсутствие новых падений backend. Два исходных сбоя следует отслеживать по имени и причине. Рабочие точки подмены провайдера в существующих тестах зависят от места вызова в `app.main`.

При дальнейших переносах важны две границы. Подписчик и фоновая задача имеют разное время жизни, вопреки описанию disconnect в `backend/GEMINI.md`. Запись объекта вложения и создание сообщения и запуска используют несколько операций сохранения. Набор проверяет последовательный повтор через HTTP и конкуренцию при создании `GenerationRun` отдельно. Одновременная доставка одинаковых HTTP-запросов и сбой между сохранением файла и фиксацией его строки остаются за пределами этого среза. Результаты относятся к SQLite, локальному хранилищу и тестовым провайдерам. Работа с реальными PostgreSQL, S3 и внешними моделями в этот прогон не входила.
