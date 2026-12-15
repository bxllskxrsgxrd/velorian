# Структура пакетов backend

Структурный перенос от локальной main `36bd7d46203e4e93c88dd8df453b40e5b7f29953`.
Ветка `refactor/backend-package-structure`. Исходная рабочая директория была чистой.

```text
backend/app/
├── __init__.py
├── main.py
├── admin_cli.py                 # совместимость python -m app.admin_cli
├── core/
│   ├── __init__.py
│   ├── config.py
│   ├── database.py
│   ├── errors.py
│   ├── models.py
│   ├── migrations.py
│   ├── observability.py
│   └── rate_limit.py
├── auth/
│   ├── __init__.py
│   ├── auth.py
│   ├── auth_routes.py
│   ├── csrf.py
│   ├── roles.py
│   └── profile.py
├── admin/
│   ├── __init__.py
│   ├── admin_cli.py
│   └── admin_users.py
├── chat/
│   ├── __init__.py
│   ├── conversations.py
│   ├── conversation_routes.py
│   ├── chat_branches.py
│   ├── branch_summaries.py
│   ├── chat_context.py
│   ├── chat_attachments.py
│   ├── memory.py
│   └── ratings.py
├── generation/
│   ├── __init__.py
│   ├── generation_routes.py
│   ├── generation_runs.py
│   ├── generation_tasks.py
│   └── generation_worker.py
├── providers/
│   ├── __init__.py
│   ├── chat_providers.py
│   ├── ai_usage.py
│   └── groq_diagnostics.py
├── knowledge/
│   ├── __init__.py
│   ├── knowledge.py
│   ├── knowledge_retrieval.py
│   ├── approaches.py
│   └── rag.py
└── documents/
    ├── __init__.py
    ├── storage.py
    ├── file_processing.py
    └── markdown_files.py
```

Все 36 прежних предметных модулей перемещены с сохранением имён файлов.
Пакеты не выполняют eager-реэкспортов. Импорты и тестовые подмены ссылаются
на канонические модули. Функции, классы и менеджер задач не дублируются.
Общие ORM-модели и миграции остаются вместе в core; роли и профиль относятся
к auth, память и рейтинги к chat, retrieval и подходы к knowledge,
файловое хранилище к documents. Новых слоёв и зависимостей нет.

`app.main:app` сохранена. Старый CLI делегирует `app.admin.admin_cli`;
проверена идентичность функций и класса ошибки. `BASE_DIR` конфигурации
скорректирован на один уровень и по-прежнему указывает на backend,
включая прежнее расположение .env и относительных файлов.

Первое сравнение OpenAPI выявило изменение генерируемых Pydantic имён
двух схем ApproachPayload после переноса. У этих классов сохранён прежний
`__module__` исключительно для совместимости опубликованных имён схем.
Эталонные JSON-файлы не изменялись. В документации обновлены ссылки.

Проверки 15 декабря 2026 года:

- Единственный полный прогон: `env PYTHON_DOTENV_DISABLED=1 GEMINI_API_KEY= FILE_STORAGE_DRIVER=local .venv/bin/python -m pytest -q --tb=short --disable-warnings`
  из backend. 215 passed, 1 failed за 11,76 с; единственное падение — имена
  схем OpenAPI, описанные выше. Восемь HTTP/NDJSON-эталонов прошли.
- После сохранения имён схем повторён только
  `tests/test_backend_contracts.py::test_openapi_matches_stage_1`: 1 passed
  за 0,07 с. Полное равенство OpenAPI: 45 путей, 60 операций, 18 схем.
  Все 216 сценариев этапа 10 прошли с учётом этой адресной перепроверки.
- `pytest --collect-only -q integration_tests`: 17 tests collected за
  0,45 с. PostgreSQL/S3-тесты и frontend повторно не запускались.
- Импортированы все модули app, разрешена точка запуска через
  `uvicorn.importer.import_from_string('app.main:app')`; проверены единый
  менеджер, BASE_DIR и идентичность CLI-экспортов. Обе команды
  `python -m app.admin_cli --help` и `python -m app.admin.admin_cli --help`
  завершились успешно, без запуска операций БД.
- AST-сравнение с исходным коммитом подтвердило неизменность тел рабочего
  кода и тестов за исключением импортов, BASE_DIR и метаданных двух схем.
  Проверены отсутствие старых плоских импортов и `git diff --check`.

Оставшихся обнаруженных регрессий нет. Проверка внешних PostgreSQL/S3-сервисов
на этой структуре ограничена импортами и сбором тестов, как предусмотрено задачей.
