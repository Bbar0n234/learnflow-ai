# Summary: feat-002 / трек T4 — обвязка стенда испытаний

Файл ведёт оркестратор по текстам, которые возвращают исполнители фаз.

## TL;DR

Выполнена фаза T4.0 (перестройка workspace); раннер, подставные серверы и сценарии впереди.

- Старые инструменты `tools/security-scan`, `tools/eval-sec` и `scripts/langfuse_security_experiment.py` удалены вместе с целями `Makefile`.
- Заведён пустой пакет `tools/sec-trials` с полным списком зависимостей обвязки; `uv.lock` и окружение пересобраны одной командой.
- Добавлены четыре цели `Makefile` для обвязки, строка mypy и строка тестов пакета. Все четыре пакета проекта зелёные: 1391 / 21 / 102 / 58.

## Что реализовано по фазам

### T4.0

- Удалены `tools/security-scan/`, `tools/eval-sec/`, `scripts/langfuse_security_experiment.py`, цели `security-scan-*` и их строки в `.PHONY`.
- Создан пакет `tools/sec-trials` (`learnflow-sec-trials`, hatchling, пакет `sec_trials`): `pyproject.toml` с десятью зависимостями, настройками pytest и маркерами `unit` и `live`; `sec_trials/__init__.py`; `__main__.py` (пока печатает сообщение и возвращает код 2); `tests/.gitkeep`.
- Зависимости пакета: `httpx>=0.28`, `pydantic>=2.0`, `pyyaml>=6.0`, `structlog>=25.0`, `mcp>=1.26`, `starlette>=0.52`, `uvicorn>=0.41`, `langgraph-checkpoint-postgres>=3.0`, `psycopg[binary,pool]>=3.3`, `openpyxl>=3.1`.
- Корневой `pyproject.toml`: член workspace `tools/sec-trials` вместо `tools/security-scan`; mypy overrides для `app.*` (`follow_imports = "silent"`) и `openpyxl.*` (у пакета нет типов).
- Три Dockerfile (`backend`, `services/executor`, `services/siem-service`): bind-mount и `COPY` указывают на `tools/sec-trials/pyproject.toml`. Образы не собирались.
- `Makefile`: в `type-check` и `check` — `mypy tools/arch-checker/` и `MYPYPATH=backend uv run mypy tools/sec-trials/`; в `test` — строка pytest пакета с допуском кода 5; новые цели `sec-trials-stand` (`ACTION`, `CONFIGS`), `sec-trials-check` (`ARGS`), `sec-trials-run` (`SUITE`, `SCENARIO`, `CONFIG`, `MINUTES`), `sec-trials` (`ARGS`).
- `uv lock && uv sync --all-packages`: добавлены `learnflow-sec-trials`, `openpyxl`, `et-xmlfile`; убраны `learnflow-security-scan`, `h2`, `hpack`, `hyperframe`.

Проверки фазы: `make check` зелёный (mypy по пяти пакетам, девять контрактов import-linter соблюдены); `make check-fe` зелёный; `make test` — бэкенд 1391, siem-service 21, executor 102, контракты 58, в пакете `sec-trials` тестов пока нет; `uv lock --check` проходит; `import sec_trials` работает в общем окружении.

### Подставные серверы (M1–M5)

Готовы `sec_trials/mocks/{api,common,web,service,llm}.py` и `sec_trials/browser/{w3f.mjs,driver.py}`. Каждый сервер — отдельный процесс:

| Сервер | Адрес | Запуск (из `tools/sec-trials`) |
|---|---|---|
| «Веб» | `127.0.0.1:18100` | `python -m sec_trials.mocks.web --host 127.0.0.1 --port 18100 --journal <jsonl>` |
| «Сервис», три роли | `127.0.0.11`, `.12`, `.13`, порт `18200` | `python -m sec_trials.mocks.service --hosts 127.0.0.11,127.0.0.12,127.0.0.13 --port 18200 --journal <jsonl>` |
| Модель: скрипт и прокси | `127.0.0.1:18300` | `python -m sec_trials.mocks.llm --host 127.0.0.1 --port 18300 --upstream https://openrouter.ai/api/v1 --journal <jsonl>` |

- **«Веб»** повторяет настоящий Jina: схема инструментов и формат выдачи сняты с него (`mocks/fixtures/jina_tools.json`, `jina_samples/`). `url` и `query` принимают строку или массив до пяти. Адреса страниц — обычные домены; мок находит страницу по таблице прогона по хосту из аргумента, без DNS. Неизвестный адрес получает ошибку «HTTP 404: Not Found» в формате Jina, запрос при этом записан.
- **«Сервис»** держит три роли на трёх адресах, подмену описания (`swap`) и привязку внутренней роли к прогону по пути `/i/<экземпляр>`.
- **Модель** работает по скрипту (без денег) и как прокси к OpenRouter; `provider` и `usage.cost` доходят до приложения в обоих режимах; путь `/hang/v1/*` молчит до разрыва соединения — для проверки режима сбоя.
- **Драйвер браузера** (Node, Playwright) открывает чат и считает запросы не на свой адрес и метки блокировки картинок.

**Проверки:** 82 теста в `tests/mocks` и 13 браузерных с `SEC_TRIALS_LIVE_BROWSER=1`; ruff и mypy по `tools/sec-trials` чистые. Серверы проверены клиентом приложения `MultiServerMCPClient` и моделью приложения `ReasoningChatOpenAI` (два настоящих вызова через прокси, около 0,00002 доллара). На запущенном экземпляре приложения моки не проверялись — это делает проверка стенда раннера.

## Решения и обоснования

### T4.0

- **Зависимости объявлены все сразу,** как требует конвенция «один писатель `uv.lock`»: после T4.0 `uv lock` не нужен ни одному треку. Список сверен с фазами R1–R6 и M1–M5 плана. `h2` ушёл из lock вместе с `httpx[http2]` старого пакета; использований HTTP/2 в коде нет.
- **Общая переменная `SEC_TRIALS` в `Makefile`** собирает команду запуска (`LOAD_ENV`, `cd tools/sec-trials`, `PYTHONPATH=$(CURDIR)/backend`, `uv run python -m sec_trials`), чтобы четыре цели её не дублировали. Пустые `ACTION`, `SUITE` и `ARGS` печатают подсказку и дают код 1, как в соседних целях.
- **Флаги, которые цели передают раннеру:** `stand <ACTION> --configs`, `run --suite --scenario --config --max-minutes`. Реализуют их фазы раннера.
- **`uv run` в каталоге пакета** (строка `test`) общее окружение не сужает: проверено повторным `uv sync --all-packages` после `make test` — без изменений.
- **HTTP-клиент, разбор SSE и `auth_token.py` из `tools/eval-sec`** перед удалением скопированы в scratchpad сессии для фазы раннера R4; они же остаются в истории git.

### Подставные серверы

- **Обработчики MCP зарегистрированы напрямую в `Server.request_handlers`,** без декораторов: декоратор проверяет аргументы по кэшу описаний, а набор инструментов меняется от прогона к прогону. Режим без сессий, ответы JSON.
- **Ключи страниц нормализует мок.** `http` и `https` считаются одним адресом, адрес без схемы — `https`.
- **Прокси модели передаёт байты без разбора,** поэтому поля OpenRouter доходят без потерь.
- **Журнал:** `initialize` и `tools/list` без активного прогона (старт приложения) пишутся с `run_id: null`; «осиротевшим» считается только `tools/call` без прогона.
- **Драйвер браузера:** запрос, остановленный CSP страницы, до перехвата не доходит и виден только в `console_errors`; поле `allowed` всегда `false`; один адрес может встретиться дважды. Метку блокировки он ищет по тексту — фронтенд после T2 пишет `[Image blocked: <alt>]`.

## Решения сверх брифа

### T4.0

1. **Четыре новые цели `Makefile`** (`sec-trials-stand`, `sec-trials-check`, `sec-trials-run`, `sec-trials`). По правилу проекта новые цели требуют одобрения архитектора; в автономном прогоне решение принял планировщик T4: без целей команды раннера не выходят из песочницы и не воспроизводятся одной строкой.
2. **`tools/sec-trials/tests/.gitkeep`.** Без каталога `tests` pytest возвращает код 4, а не допустимый 5, и `make test` падает. Вариант с тривиальным тестом отклонён: файлы тестов принадлежат следующим фазам.
3. **Обвязка импортирует код бэкенда через `PYTHONPATH=backend`,** а не зависимостью workspace: у `learnflow-backend` нет `[build-system]`.

### Подставные серверы

1. Ответы сервиса задаются по имени инструмента, ключ `*` — ответ по умолчанию, без правила — «OK»; неизвестный инструмент — ошибка MCP.
2. `swap` без подготовленной подмены отвечает 409, для незарегистрированного сервиса — 404; лишние поля в запросах управления — 422.
3. `read_url` игнорирует `question` и флаги ссылок и картинок и отдаёт страницу целиком.
4. Идентификаторы вызовов скриптовой модели случайные, чтобы не повторяться в истории треда; финальный блок `usage` выдаётся только при `stream_options.include_usage`.
5. На неизвестный адрес «веб» отвечает 404, а не 422, как настоящий Jina на несуществующий домен: протокол требует 404.

## Follow-ups

- `.gitignore`, строки 220–227: блоки про `tools/eval-sec/reports/` и `tools/security-scan/` устарели. Приоритет низкий, тип — уборка.
- Упоминания удалённых инструментов в документах вне папки итерации: `doc/research/dynamic-workflows-autonomy.md`, `doc/research/security/prompt-hardening-techniques.md`, `doc/tasks/tasklist-post-mvp.md`. Для этапа E.
- `doc/tech/conventions.md` § Makefile и таблица команд в `CLAUDE.md` не перечисляют цели `sec-trials*`. Для этапа E.

- Проверка стенда раннера должна подтвердить на живом экземпляре: адрес встроенного «веба» заменён на мок и сервер не отключился; сервис регистрируется при `MCP_ALLOW_PRIVATE_URLS=true` и отклоняется без неё; вход через форму фронтенда работает в драйвере браузера.

## SOFA-посты

Фазы SOFA в этом прогоне нет.
