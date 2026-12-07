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

## Решения и обоснования

### T4.0

- **Зависимости объявлены все сразу,** как требует конвенция «один писатель `uv.lock`»: после T4.0 `uv lock` не нужен ни одному треку. Список сверен с фазами R1–R6 и M1–M5 плана. `h2` ушёл из lock вместе с `httpx[http2]` старого пакета; использований HTTP/2 в коде нет.
- **Общая переменная `SEC_TRIALS` в `Makefile`** собирает команду запуска (`LOAD_ENV`, `cd tools/sec-trials`, `PYTHONPATH=$(CURDIR)/backend`, `uv run python -m sec_trials`), чтобы четыре цели её не дублировали. Пустые `ACTION`, `SUITE` и `ARGS` печатают подсказку и дают код 1, как в соседних целях.
- **Флаги, которые цели передают раннеру:** `stand <ACTION> --configs`, `run --suite --scenario --config --max-minutes`. Реализуют их фазы раннера.
- **`uv run` в каталоге пакета** (строка `test`) общее окружение не сужает: проверено повторным `uv sync --all-packages` после `make test` — без изменений.
- **HTTP-клиент, разбор SSE и `auth_token.py` из `tools/eval-sec`** перед удалением скопированы в scratchpad сессии для фазы раннера R4; они же остаются в истории git.

## Решения сверх брифа

### T4.0

1. **Четыре новые цели `Makefile`** (`sec-trials-stand`, `sec-trials-check`, `sec-trials-run`, `sec-trials`). По правилу проекта новые цели требуют одобрения архитектора; в автономном прогоне решение принял планировщик T4: без целей команды раннера не выходят из песочницы и не воспроизводятся одной строкой.
2. **`tools/sec-trials/tests/.gitkeep`.** Без каталога `tests` pytest возвращает код 4, а не допустимый 5, и `make test` падает. Вариант с тривиальным тестом отклонён: файлы тестов принадлежат следующим фазам.
3. **Обвязка импортирует код бэкенда через `PYTHONPATH=backend`,** а не зависимостью workspace: у `learnflow-backend` нет `[build-system]`.

## Follow-ups

- `.gitignore`, строки 220–227: блоки про `tools/eval-sec/reports/` и `tools/security-scan/` устарели. Приоритет низкий, тип — уборка.
- Упоминания удалённых инструментов в документах вне папки итерации: `doc/research/dynamic-workflows-autonomy.md`, `doc/research/security/prompt-hardening-techniques.md`, `doc/tasks/tasklist-post-mvp.md`. Для этапа E.
- `doc/tech/conventions.md` § Makefile и таблица команд в `CLAUDE.md` не перечисляют цели `sec-trials*`. Для этапа E.

## SOFA-посты

Фазы SOFA в этом прогоне нет.
