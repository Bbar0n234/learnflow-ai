# Implementation Plan: feat-002 / трек D1 — снос старой защиты

## Контекст

D1 — первый последовательный шаг этапа C. Он только убирает старую защиту из бэкенда, пакетов и конфигов; новую защиту строит T1. После D1 система работает на старом контракте `SecurityGuard.check` (вердикт `Verdict`), но без canary, детекторов Paired и Fragment, проверок сообщения и ответа, проверки аргументов в узле агента, проверок записи через REST, блокировки треда и пометок скрытых сообщений. Проверка результата инструмента и проверка описаний MCP продолжают работать как сейчас, только срабатывание больше не блокирует тред.

Источники:

- tasklist: [`doc/tasks/tasklist-security.md`](../../../../../tasklist-security.md), feat-002, «Этап C: Реализация защиты», Definition of Done;
- [design-brief](../../design-brief.md): раздел «Что убирается», строки «убрать» таблицы «Изменения по модулям», секция «Партиция треков» (границы D1);
- [журнал прогона](../../run-journal.md), «Общие правила субагентам»;
- конвенции: `doc/tech/conventions.md` (импорты, env, комментарии без номеров фаз), `doc/tech/conventions/db.md` § Database migrations, `doc/tech/conventions/testing.md`;
- ADR-034 (заменяет ADR-017, 022, 023, 024).

Скоуп файлов: весь `backend/` (код, тесты, миграция), `packages/siem-contracts`, `packages/testing`, `configs/`, `services/*/tests` при необходимости. Не трогаются: `frontend/**` (T2), `tools/security-scan`, `tools/eval-sec`, `scripts/langfuse_security_experiment.py`, `Makefile`, корневой `pyproject.toml`, `uv.lock` (T4), `doc/` вне папки итерации.

## Что остаётся работать и что уходит

После D1 работают четыре точки, все на старом контракте `check`:

| Точка | Где | Поведение после D1 |
|---|---|---|
| `tool_result` | `app/agent/tool_guards.py`: `execute_tools_guarded` → `_run_and_check` → `guard_tool_result`; вызывается из `tools_node` в `app/agent/graph.py:build_graph` и из `tools_node` в `app/agent/subagents/graph.py:build_subagent_graph` | Как сейчас: невидимые символы у `execute_code`/`run_command` вычищаются, остальное при срабатывании заменяется заглушкой `redacted_tool_result`. Флаг на заглушке не ставится, тред не блокируется, ход продолжается |
| `mcp_metadata` при старте | `app/main.py:_validate_builtin_mcp` | Как сейчас |
| `mcp_metadata` при регистрации и правке | `app/services/mcp_server.py`: `guard_and_persist`, `update_and_reguard` → `_guard_blob` | Как сейчас |

Уходят с именами:

| Что | Где сейчас |
|---|---|
| `user_input`, `final_output` (потоковая проверка хвоста, проверка ответа в конце, пост-проверка редакций) | `app/agent/runtime_security.py`: `RuntimeSecurityEnforcer.check_user_input`, `check_mid_stream`, `check_final_output`, `inspect_in_graph`, `_redact_final_output`, `_persist_user_input_block`, `_mark_blocked`; вызовы в `app/agent/runner.py:LangGraphAgentRunner.stream._run_turn` |
| `tool_call_arg` в узле агента | `app/agent/tool_guards.py:guard_tool_call_args`; вызовы в `agent_node` (`app/agent/graph.py`) и `llm_node` (`app/agent/subagents/graph.py`) |
| Срез вызовов в ленте | `app/agent/stream_events.py:StreamEventMapper` (`note_call_announced`, `updates`, событие `tool_call_cancelled`) |
| Три записи через REST | `LangGraphUserMemoryService.update_instructions` (`app/services/user_memory.py`), `LangGraphSphereService.update` (`app/services/sphere.py`), `LangGraphSkillContextService.update_document` (`app/services/skill_context.py`) и параметр `guard` их фабрик: `get_sphere_service` (`app/api/deps.py`), фабрики в `app/api/routes/user_memory.py` и `app/api/routes/skill_context.py` |
| Блокировка треда | `ThreadView.security_blocked`; `ThreadViewRepository.mark_security_blocked`, `is_security_blocked`, условие в `apply_generated_title`; `_title_write_blocked` (`app/services/chat_title.py`); `require_unblocked_thread` (`app/api/deps.py`) и её подключение в `app/api/routes/messages.py`; поле в `app/api/schemas/chats.py` и `app/api/routes/chats.py` |
| SSE | `security_block`, `final_output_review_started`, `final_output_review_complete`, `tool_call_cancelled` |
| Трассировка блокировок | `AgentRunSpan.score`, `finalize_blocked`, `record_mid_stream_hit` (`app/agent/tracing.py`) |
| Пометки скрытых сообщений | `security_redacted`, `original_detection_layer`, `SecurityMessages.redacted_user_facing`, ветки `CheckpointHistory.history` / `_build_turn_message`, `CheckpointHistory.latest_redaction`, `InGraphSecurityHit` |
| Canary | `CANARY_SECRET`, `app/agent/security/canary.py`, `detectors/canary.py`, `render_canary_section`, `canary_prefix`, `AgentContext.canary_token`, параметр `canary_token` в раннере, субагенте, `tool_guards`, `check` |
| Paired, Fragment, корпус | `detectors/paired.py`, `detectors/fragment.py`, `detectors/normalize.py` (нужен только им), `security/corpus.py`, `DetectorsConfig`, `DetectionLayer.CANARY/PAIRED/FRAGMENT`, раздел `detectors` в `security.yaml`, пересборка guard в `main.py` |
| Защита промпта | абзацы 2–3 `security_preamble`, запрет называть инструменты в `system.txt`, граница PROTECTED / DISCLOSABLE в промпте классификатора и `security.yaml` |
| Мёртвые типы событий | все пять `agent.guard.output.*`, `agent.guard.input.classifier_suspicious`, `agent.runtime.canary.stream_aborted` |

## Решения планировщика

Каждое закрывает вопрос, где бриф допускает одну разумную трактовку. Исполнитель переносит их в `## Решения сверх брифа` своего `summary.md`.

1. **`StreamEventMapper` удаляется целиком**, вместе с параметром `event_mapper_factory` у `LangGraphAgentRunner`, его передачей в `main.py`, веткой `mode == "updates"` в раннере и режимом `"updates"` в `stream_mode`. Единственное, что класс порождал, — `tool_call_cancelled`; без него `updates()` всегда возвращает пустой список. Вариант «оставить пустой класс» отвергнут: мёртвый код. `TokenChunkMapper` остаётся.
2. **Поле `redacted` истории уходит из API**: `Message.redacted` (`app/services/agent_runner.py`), `MessageOut.redacted` (`app/api/schemas/chats.py`), передача в `app/api/routes/chats.py`. Оно выставлялось только ветками `security_redacted`, после их удаления всегда `False`. Фронтенд читает его как необязательное (`redacted?: boolean` в `shared/api/chats.ts`, ветки в `MessageItem.tsx`) — отсутствие поля равно `false`, проверки фронтенда не ломаются. **Для оркестратора:** передать T2, что ветки `message.redacted` в `MessageItem.tsx` и поле в `chats.ts` стали мёртвыми.
3. **Параметры `skip_classifier` и `observe` уходят из `SecurityGuard.check` в D1** вместе с `canary_token`: оба нужны были только потоковой проверке ответа, которую D1 убирает. Если после этого параметр `enabled` у `GuardObserver.observe` больше никто не передаёт — он тоже уходит вместе со своим тестом. `history` остаётся `Sequence[BaseMessage]` — новый контракт с `GuardHistory` и `signal_context` строит T1.
4. **Автозаголовок стартует сразу**, когда у треда заглушка-заголовок: задача генерации создаётся до первого события раннера, без ожидания «прошедшего» события. Опрос готовности и правило «после терминального события заголовок в поток не идёт» остаются. Бриф: «после её удаления заголовок генерируется без ожидания».
5. **`_title_write_blocked` не переименовывается, а встраивается**: остаётся одно условие `thread_view.title != DEFAULT_CHAT_TITLE`, проверка ранней отсечки пишется на месте. В `apply_generated_title` остаётся условие на заголовок-заглушку.
6. **Сборка guard в `main.py` становится одной** уже в D1: после удаления Paired и Fragment пересборке после `run_subagent` нечего пересобирать. `_build_security_guard(tools)` превращается в одну сборку без аргумента; при выключенном тумблере guard по-прежнему `None` — «guard всегда, классификатор по тумблеру» делает T1.
7. **Удаление `CANARY_SECRET` правит `.env.example` и `docker-compose.yml`** (в `.env.local.example` переменной нет). По жёсткому правилу env-переменная уходит атомарно из всех мест; D1 идёт до D2 и T1, пересечения по этим файлам нет.
8. **Граница PROTECTED / DISCLOSABLE убирается удалением, без новых критериев.** В `configs/prompts/security-classifier.txt` удаляется блок `<disclosure_boundary>`, упоминания PROTECTED material, canary, hardening preamble и абзац `<calibration>` про ответы о возможностях продукта. В `configs/security.yaml` удаляются раздел `detectors`, пункты убранных точек, пункт `tool_call_arg` целиком (вызывающего кода после D1 нет, T1 заводит точку заново с новым текстом) и предложения слота `mcp_metadata`, держащиеся только на PROTECTED; предложение без опоры удаляется, а не перефразируется. Формат ответа одним словом CLEAN / SUSPICIOUS / INJECTION остаётся: его меняет T1 вместе с `Decision`. Копии промптов в Langfuse D1 не трогает: в среде нет Langfuse, публикация — при выкате (бриф, «Наблюдаемость»).
9. **Каталог `backend/tests/canary/` остаётся.** Там smoke-тесты тестовой обвязки («canary» в смысле проверки шва), к canary-токену отношения не имеют. Так же остаётся `EXECUTOR_CANARY_SECRET` в `services/executor/tests/runner/test_run_job.py` — это имя-приманка в тесте изоляции окружения. Обе находки исключаются из итоговой проверки grep.
10. **Мёртвые типы событий удаляются в D1**, хотя `packages/siem-contracts` значится и в файлах T1. Это удаление из раздела «Что убирается», а D1 идёт строго раньше T1. `guard.py` при этом перестаёт выбирать тип события по направлению и всегда пишет `agent.guard.input.*`: после D1 `check` вызывают только входящие точки (`tool_result`, `mcp_metadata`). Новые типы `agent.egress.*` и `agent.state_change.*` добавляет T1.
11. **Тестов на «ход на ранее заблокированном треде проходит» D1 не пишет.** После сноса понятия блокировки в коде не остаётся, построить такой тред в тесте нечем; поведение проверяется миграцией (строка с `security_blocked=true` переживает `upgrade`) и отсутствием ворот на маршруте сообщений. Пункт DoD закрывает T1 или интеграционный прогон.

## Фазы

Порядок выбран так, чтобы каждое промежуточное состояние собиралось: сначала уходит потребитель механизма, потом сам механизм. Canary живёт до последней фазы, потому что его читают и enforcer (фаза 1), и `guard_tool_call_args` (фаза 2).

Общая проверка тестов во всех фазах, из корня репозитория. Тест `backend/tests/agent/test_pricing_external.py::test_active_model_prices_within_drift_tolerance` красный на `develop` (дрейф живых цен `z-ai/glm-5.2`, чинит D2) и **не считается провалом D1**. Он исключается из прогона, потому что `make test` останавливается на первом упавшем пакете и иначе не дошёл бы до остальных:

```bash
# бэкенд целиком, без известного красного теста
make test-scope P="backend/tests --deselect tests/agent/test_pricing_external.py::test_active_model_prices_within_drift_tolerance"
# остальные пакеты цели test — отдельными командами
uv run --package siem-service pytest -c services/siem-service/pyproject.toml --rootdir services/siem-service services/siem-service/tests
uv run --package executor pytest -c services/executor/pyproject.toml --rootdir services/executor services/executor/tests
make test-contracts
```

Идентификатор в `--deselect` отсчитывается от `--rootdir backend`, поэтому без префикса `backend/` (проверено при планировании: «1 deselected»). Тесты с testcontainers требуют запущенного Docker-демона (журнал, «Как поднять среду»). Для быстрой проверки по ходу фазы — `make test-scope P=backend/tests/<каталог>`.

### D1.1: Проверки сообщения и ответа

**Цель:** убрать `RuntimeSecurityEnforcer` и всё, что он порождал в раннере, трассировке и сервисе чата.

**Изменения:**

- `backend/app/agent/runtime_security.py` — удалить файл.
- `backend/app/agent/runner.py` — убрать параметр и поле `enforcer`, проверку `user_input` до графа, потоковую проверку хвоста (`tail_window_len`, `chunks_processed`, `injection_emitted`), проверку ответа в конце и пару `final_output_review_*`, пост-проверку `inspect_in_graph`, все `security_block`, вызовы `span.score`, `span.finalize_blocked`, `span.record_mid_stream_hit`. `span.set_output(full_response)` вызывается на каждом ходе без ошибки. Генерация canary-токена и `note_call_announced` пока остаются (уходят в D1.4 и D1.2). Поправить докстринги класса и `_run_turn`.
- `backend/app/agent/tracing.py` — убрать `score`, `finalize_blocked`, `record_mid_stream_hit`, параметр `security_messages` у `AgentRunSpan` и `AgentRunTracer`; лишние импорты; докстринг модуля.
- `backend/app/agent/checkpoint_history.py` — убрать `latest_redaction` и `InGraphSecurityHit` с их импортами. Ветки `security_redacted` — в D1.2.
- `backend/app/agent/security/types.py` — убрать `Checkpoint.USER_INPUT`, `Checkpoint.FINAL_OUTPUT` и их строки в `_DIRECTION_MAP`.
- `backend/app/agent/security/detectors/canary.py`, `detectors/unicode.py` — убрать эти две точки из `applies_to`.
- `configs/security.yaml` — убрать `checkpoints.user_input` и `checkpoints.final_output`.
- `backend/app/services/chat.py` — убрать `_TITLE_GUARD_CLEARED_TYPES` и ожидание по нему (решение 4); убрать `security_block` из терминальных событий; поправить комментарии.
- `backend/app/main.py` — убрать импорт и сборку `RuntimeSecurityEnforcer`; `AgentRunTracer` без `security_messages`; раннер без `enforcer`.

**Тесты:**

- удалить целиком: `backend/tests/security/test_runtime_security.py`;
- править:
  - `backend/tests/agent/test_runner.py`, `test_runner_stream_contract.py`, `test_compaction_stream.py`, `backend/tests/subagents/test_stream_isolation.py` — сборка раннера без enforcer; убрать тесты блокировки сообщения, потоковой проверки, проверки ответа и пост-проверки. Остаются порядок событий, отмена, ошибки, фильтрация токенов субагента, компакция;
  - `backend/tests/agent/test_tracing.py` — убрать тесты трёх удалённых методов, остальное без изменений;
  - `backend/tests/agent/test_checkpoint_history.py` — убрать тесты `latest_redaction`;
  - `backend/tests/chat/conftest.py` — убрать из `RUNNER_FORWARDED_TYPES` `security_block` и `final_output_review_*`, убрать их построители и упоминания в комментарии-словаре;
  - `backend/tests/chat/test_chat_service.py` — словарь типов по-прежнему сверяется с кодом через AST; тест `test_title_trigger_classifies_every_runner_event_type` удалить; терминальные тесты без `security_block`; добавить тест: заголовок запрашивается, даже если раннер выдал только `stream_started` и `cancelled`;
  - `backend/tests/chat/test_auto_title_relay.py`, `test_auto_title_stream.py`, `test_message_stream.py`, `test_stream_wire_contract.py` — убрать кадры `security_block` и `final_output_review_*`, ожидания под ворота заголовка;
  - `backend/tests/security/test_types.py` — параметры `direction_of` без убранных точек.

**Verification:**

- `make check` зелёный;
- тесты по общей команде выше зелёные (кроме известного);
- `grep -rnE "RuntimeSecurityEnforcer|runtime_security|final_output_review|security_block\b|finalize_blocked|record_mid_stream_hit|latest_redaction|inspect_in_graph|_TITLE_GUARD_CLEARED_TYPES|USER_INPUT|FINAL_OUTPUT" backend/app backend/tests configs packages` пуст (без учёта `security_blocked`, который уходит в D1.3).

### D1.2: Проверка аргументов в узле агента и пометки скрытых сообщений

**Цель:** убрать `guard_tool_call_args` с порождённым им срезом вызовов в ленте и все пометки `security_redacted`.

**Изменения:**

- `backend/app/agent/tool_guards.py` — удалить `guard_tool_call_args` и импорт `json`, если больше не нужен; в `guard_tool_result` убрать раннее возвращение по `security_redacted` и флаги `security_redacted` / `original_detection_layer` на заглушке (заглушка остаётся: `ToolMessage` с тем же `id`, `tool_call_id`, `name`, текстом `tool_result_stub` и исходными `additional_kwargs`). Поправить докстринги модуля и функций: нет блокировки треда, нет `runtime_security.py`, нет «stub + blocked thread».
- `backend/app/agent/graph.py` — убрать шаг 5 в `agent_node` и импорт.
- `backend/app/agent/subagents/graph.py` — убрать проверку в `llm_node`, импорт, абзац докстринга про `TOOL_CALL_ARG`.
- `backend/app/agent/stream_events.py` — удалить `StreamEventMapper` (решение 1); докстринг модуля и `TokenChunkMapper` без `tool_call_cancelled`.
- `backend/app/agent/runner.py` — убрать `event_mapper_factory`, `note_call_announced`, ветку `updates` и режим `"updates"`.
- `backend/app/main.py` — не передавать `event_mapper_factory`; `CheckpointHistory(checkpointer)` без `security_messages`.
- `backend/app/agent/checkpoint_history.py` — убрать параметр `security_messages` и ветки `security_redacted` в `history` и `_build_turn_message`: пользовательское сообщение всегда показывает свой текст и вложения, финальное сообщение агента — свой текст и рассуждение. Комментарий про «security-redacted response has its tool_calls stripped» убрать.
- `backend/app/agent/security/types.py` — убрать `SecurityMessages.redacted_user_facing`; `redacted_tool_result` остаётся.
- `configs/security.yaml` — убрать `messages.redacted_user_facing`.
- `backend/app/services/agent_runner.py`, `backend/app/api/schemas/chats.py`, `backend/app/api/routes/chats.py` — убрать поле `redacted` (решение 2).

**Тесты:**

- править:
  - `backend/tests/agent/test_tool_guards.py` — убрать тесты `guard_tool_call_args` и проверки флагов; заглушка результата и очистка невидимых символов остаются;
  - `backend/tests/agent/test_graph.py`, `backend/tests/subagents/test_graph.py`, `backend/tests/subagents/conftest.py` (`SelectiveGuard`: убрать ветку под `TOOL_CALL_ARG`), `test_subagent_lifecycle_events.py` — убрать сценарии среза вызовов; проверка `tool_result` остаётся;
  - `backend/tests/agent/test_stream_events.py` — убрать тесты `StreamEventMapper`, оставить `tool_result_envelope`, `artifact_envelopes`, репортер;
  - `backend/tests/agent/test_runner.py`, `test_runner_stream_contract.py` — без фабрики маппера и `tool_call_cancelled`;
  - `backend/tests/agent/test_checkpoint_history.py` — убрать тесты подмены текста; конструктор без `security_messages`;
  - `backend/tests/agent/test_graph_factory.py`, `test_compaction_stream.py`, `backend/tests/subagents/test_stream_isolation.py` — `CheckpointHistory` без второго аргумента;
  - `backend/tests/chat/conftest.py`, `test_chat_service.py`, `test_stream_wire_contract.py` — убрать `tool_call_cancelled` из словаря, построитель и кадры;
  - тесты истории чата в `backend/tests/chat/` — без поля `redacted` в ответе.

**Verification:**

- `make check` зелёный;
- тесты по общей команде зелёные;
- `grep -rnE "guard_tool_call_args|tool_call_cancelled|note_call_announced|StreamEventMapper|security_redacted|original_detection_layer|redacted_user_facing" backend/app backend/tests configs packages` пуст;
- срабатывание на результате инструмента в тесте `test_tool_guards.py` даёт заглушку без флагов, соседний результат проходит.

### D1.3: Блокировка треда и проверки записи через REST

**Цель:** убрать колонку `security_blocked` миграцией, всё чтение и запись блокировки, и три проверки записи через REST.

**Изменения:**

- `backend/app/models/thread_view.py` — убрать колонку `security_blocked` и ставшие лишними импорты (`Boolean`, `text`).
- Новая миграция в `backend/alembic/versions/` — только через `make migration`, порядок ниже.
- `backend/app/repositories/thread_view.py` — удалить `mark_security_blocked`, `is_security_blocked`; в `apply_generated_title` оставить условие на заглушку-заголовок; поправить докстринг.
- `backend/app/services/chat_title.py` — убрать `_title_write_blocked` (решение 5); комментарии без «blocked».
- `backend/app/api/deps.py` — удалить `require_unblocked_thread`; `get_sphere_service` без `guard`.
- `backend/app/api/routes/messages.py` — убрать `dependencies=[Depends(require_unblocked_thread)]` и импорт.
- `backend/app/api/schemas/chats.py` (три места), `backend/app/api/routes/chats.py` (два места) — убрать `security_blocked`.
- `backend/app/services/user_memory.py`, `sphere.py`, `skill_context.py` — убрать параметр `guard`, проверку перед записью, импорты guard и типов защиты. `SecurityPolicyViolationError` остаётся: его поднимают `mcp_server.py` и `url_validator.py`.
- `backend/app/api/routes/user_memory.py`, `backend/app/api/routes/skill_context.py` — фабрики без `guard`.
- `backend/app/agent/security/types.py` — убрать `CUSTOM_INSTRUCTIONS_WRITE`, `KS_WRITE_REST`, `SKILL_CONTEXT_WRITE` и их строки в `_DIRECTION_MAP`; `detectors/canary.py`, `detectors/unicode.py` — `applies_to` без них.
- `configs/security.yaml` — убрать три пункта.

**Миграция.** Все команды из корня репозитория, Postgres — отдельный контейнер на свободном порту. Файла `.env` нет, переменные задаются в окружении; `Settings` без дефолта требует `JWT_SECRET` и `EXECUTOR_AUTH_TOKEN`, `DATABASE_URL` указывает на контейнер. Порт 55432 перед запуском проверить: `ss -ltn | grep 55432` должен быть пуст, иначе взять другой; занятый порт — инфраструктурный конфликт, остановиться и сообщить.

```bash
export DATABASE_URL=postgresql+psycopg://learnflow:learnflow@localhost:55432/learnflow
export JWT_SECRET=dev-only EXECUTOR_AUTH_TOKEN=dev-only
docker run -d --rm --name d1-migration-pg \
  -e POSTGRES_USER=learnflow -e POSTGRES_PASSWORD=learnflow -e POSTGRES_DB=learnflow \
  -p 127.0.0.1:55432:5432 postgres:16-alpine
until docker exec d1-migration-pg pg_isready -U learnflow -d learnflow; do sleep 1; done
make migrate                                   # до head, колонка есть
# строка с заблокированным тредом — проверить, что снос не теряет тред
docker exec d1-migration-pg psql -U learnflow -d learnflow -c "\d thread_views"
# (вставить пользователя, проект и тред с security_blocked=true по колонкам из \d,
#  либо проверить на пустой таблице, если вставка упирается в ограничения)
# правка модели — если ещё не сделана
make migration msg="drop security_blocked from thread_views"
# прочитать файл: upgrade = op.drop_column("thread_views", "security_blocked");
# downgrade = op.add_column(... sa.Boolean() ..., server_default=sa.text("false"), nullable=False)
make migrate                                   # upgrade: колонки нет, тред на месте
make downgrade                                 # downgrade: колонка вернулась со значением false
make migrate                                   # снова upgrade
uv run alembic -c backend/alembic.ini check    # дрейфа нет
docker stop d1-migration-pg                    # контейнер с --rm удалится сам
```

Если `downgrade` в сгенерированном файле не несёт `server_default`, добавление NOT NULL колонки упадёт на непустой таблице. Тогда правка сгенерированного файла одной строкой допустима (`conventions/db.md`, шаг 5: «прочитать, при необходимости отредактировать»); заголовок `# Manual migration` не нужен — миграция остаётся автосгенерированной. Миграцию `a1e5c2d07f2b_add_security_blocked_to_thread_views.py` не трогать: это история схемы. Тест `backend/tests/migrations/test_migration_drift.py` ловит модель без миграции, поэтому модель и миграция идут в одной фазе.

**Тесты:**

- удалить целиком: `backend/tests/skill_context/test_skill_context_checkpoint.py` — все четыре теста про убранную точку `SKILL_CONTEXT_WRITE`;
- править:
  - `backend/tests/projects/test_thread_view_repository.py` — убрать тесты `mark_security_blocked` / `is_security_blocked` и случай «заблокирован» в `apply_generated_title`;
  - `backend/tests/chat/test_chat_title_generator.py` — убрать параметр `security_blocked` и случай «заблокирован»; случай «заголовок уже не заглушка» остаётся;
  - `backend/tests/chat/test_chat_management_routes.py` — удалить тесты «rename/delete на заблокированном треде» и ассерты поля;
  - `backend/tests/chat/test_message_stream.py`, `conftest.py` — убрать проверку ответа 403 на заблокированный тред и `security_blocked` в фикстурах; проверка 404 остаётся;
  - `backend/tests/personalization/test_user_memory_service.py`, `test_user_memory_routes.py`, `conftest.py`; `backend/tests/sphere/test_sphere_service.py`, `test_sphere_api.py`, `conftest.py`; `backend/tests/skill_context/test_skill_context_service.py`, `test_skill_context_routes.py`, `conftest.py` — убрать тесты отказа записи по вердикту и установку `security_guard` для этих сервисов; запись и чтение проверяются как раньше. В `backend/tests/personalization/conftest.py` `app.state.security_guard` остаётся, если его читают маршруты MCP;
  - `backend/tests/security/test_types.py` — без убранных точек.

**Verification:**

- `make check` зелёный;
- тесты по общей команде зелёные, включая `backend/tests/migrations/test_migration_drift.py`;
- миграция проверена по командам выше: `upgrade` → `downgrade` → `upgrade` проходят, `alembic check` без дрейфа, контейнер остановлен;
- `grep -rnE "security_blocked|is_security_blocked|mark_security_blocked|require_unblocked_thread|_title_write_blocked|CUSTOM_INSTRUCTIONS_WRITE|KS_WRITE_REST|SKILL_CONTEXT_WRITE|custom_instructions_write|ks_write_rest|skill_context_write" backend/app backend/tests configs packages` пуст, кроме `backend/alembic/versions/a1e5c2d07f2b_*` и новой миграции.

### D1.4: Защита промпта, детекторы и мёртвые типы событий

**Цель:** убрать canary, Paired, Fragment, корпус, абзацы сокрытия, запрет называть инструменты, границу PROTECTED / DISCLOSABLE и мёртвые типы событий; свести сборку guard к одной.

**Изменения:**

- Canary:
  - `backend/app/config.py` — убрать `canary_secret`; комментарий к `llm_defense_enabled` не трогать (его меняет T1);
  - `.env.example`, `docker-compose.yml` — убрать `CANARY_SECRET` (решение 7);
  - удалить `backend/app/agent/security/canary.py`, `backend/app/agent/security/detectors/canary.py`;
  - `backend/app/agent/security/detectors/unicode.py` — убрать импорт и реэкспорт `check_canary_in_text`;
  - `backend/app/agent/graph.py` — убрать `AgentContext.canary_token` и передачу в `build_system_message` и `execute_tools_guarded`;
  - `backend/app/agent/runner.py` — убрать `canary_secret`, генерацию токена, передачу в `AgentContext`;
  - `backend/app/agent/tool_guards.py` — убрать `canary_token` из `guard_tool_result`, `_run_and_check`, `execute_tools_guarded`;
  - `backend/app/agent/subagents/graph.py`, `subagents/runner.py`, `backend/app/agent/tools/subagents.py` — убрать `canary_token`; комментарий про «canary checks» в `subagents/runner.py`;
  - `backend/app/agent/prompt_builder.py` — удалить `render_canary_section`; `render_security_preamble_section` без токена либо инлайн `fragments.security_preamble`; `build_system_message` без `canary_token`;
  - `backend/app/agent/config.py` — убрать `"canary_prefix"` из `_SECURITY_HEADER_KEYS`;
  - `backend/app/agent/security/guard.py` — убрать параметры `canary_token`, `skip_classifier`, `observe` и контекст `ctx` с токеном (решение 3);
  - `backend/app/main.py` — убрать предупреждение `CANARY_SECRET` и передачу `canary_secret` раннеру.
- Детекторы и корпус:
  - удалить `backend/app/agent/security/detectors/paired.py`, `fragment.py`, `normalize.py`, `backend/app/agent/security/corpus.py`;
  - `detectors/__init__.py`, `security/__init__.py` — почистить экспорты;
  - `security/types.py` — убрать `DetectionLayer.CANARY`, `PAIRED`, `FRAGMENT`, `PairedDetectorConfig`, `FragmentDetectorConfig`, `DetectorsConfig` и поле `detectors` у `SecurityConfig`;
  - `security/guard.py` — `_LAYER_ORDER` без убранных слоёв или удалить, если остаётся один детектор;
  - `configs/security.yaml` — убрать раздел `detectors`;
  - `backend/app/main.py` — одна сборка guard без корпуса и реестра инструментов (решение 6); убрать длинные комментарии про промежуточный guard у `SubagentRunner` и пересборку.
- Защита промпта:
  - `configs/prompt_fragments.yaml` — в `security_preamble` оставить только первый абзац внутри `<system_instructions>`; убрать `headers.canary_prefix`;
  - `configs/prompts/system.txt` — в `<internal_tools>` убрать запрет описывать инструменты, называть их и воспроизводить схемы; первое предложение про назначение инструментов остаётся;
  - `configs/prompts/security-classifier.txt`, `configs/security.yaml` — граница PROTECTED / DISCLOSABLE по решению 8.
- События:
  - `packages/siem-contracts/siem_contracts/vocabulary.py`, `__init__.py` — убрать `AGENT_GUARD_OUTPUT_CLASSIFIER_INJECTION`, `..._SUSPICIOUS`, `..._CLEAN`, `AGENT_GUARD_OUTPUT_CANARY_LEAK`, `AGENT_GUARD_OUTPUT_DETERMINISTIC_HIT`, `AGENT_GUARD_INPUT_CLASSIFIER_SUSPICIOUS`, `AGENT_RUNTIME_CANARY_STREAM_ABORTED` из констант, `EventType` и `__all__`;
  - `backend/app/agent/security/guard.py` — всегда `agent.guard.input.*` (решение 10).
- `packages/testing/learnflow_testing/fakes.py` — `StubGuard.check` без `canary_token`, `skip_classifier`, `observe` (и без них в `call_records`); `Verdict` остаётся. `packages/testing/learnflow_testing/workspace.py` — контекст без `canary_token`.

**Тесты:**

- удалить целиком: `backend/tests/security/test_canary_token.py`, `backend/tests/security/test_corpus.py`;
- править:
  - `backend/tests/security/test_detectors.py` — убрать тесты `normalize`, canary, Fragment, Paired; тесты Unicode и `sanitize_invisible_chars` остаются;
  - `backend/tests/security/test_guard.py` — убрать `test_check_skip_classifier_returns_clean_without_running_it` и детектор canary в построении; ветки детектора, классификатора и деградации остаются;
  - `backend/tests/security/conftest.py` — построитель guard без canary;
  - `backend/tests/security/test_llm_defense_toggle.py` — системный промпт несёт преамбулу без canary; набор гасимых ключей без `canary_prefix`; тесты `_validate_builtin_mcp` остаются;
  - `backend/tests/security/test_event_vocabulary_contract.py` — ожидаемые типы без `agent.guard.output.*`;
  - `backend/tests/security/test_types.py`, `test_observer.py` — без убранных слоёв; параметр `enabled` у `observe` по решению 3;
  - `backend/tests/agent/test_tracing.py`, `test_checkpoint_history.py` и любые другие тесты, где `DetectionLayer.CANARY` / `PAIRED` / `FRAGMENT` используются как произвольное значение слоя, — заменить на `DetectionLayer.UNICODE`;
  - `backend/tests/agent/test_prompt_builder.py` — убрать тесты canary-секции; преамбула проверяется как текст первого абзаца;
  - `backend/tests/agent/test_config.py` — без `canary_prefix`;
  - `backend/tests/agent/conftest.py`, `test_graph.py`, `test_graph_factory.py`, `test_runner.py`, `test_compaction_stream.py`, `test_tool_guards.py`, `backend/tests/subagents/conftest.py`, `test_graph.py`, `test_subagent_lifecycle_events.py` — `AgentContext`, раннер, `execute_tools_guarded`, `build_subagent_graph`, `SubagentRunner.run` без `canary_token` / `canary_secret`;
  - `backend/tests/personalization/test_mcp_server_service.py` — если сверяет `call_records` с убранными ключами;
  - `backend/tests/security/test_event_processor.py` — значение `"canary"` в произвольных метаданных заменить нейтральным (`"unicode"`), смысл теста не меняется;
  - `packages/siem-contracts/tests/` — тесты целостности словаря проходят без правок; если какой-то тест перечисляет удалённые константы — убрать их.

**Verification:**

- `make check` зелёный, включая mypy по `tools/security-scan` (он не импортирует бэкенд, правки D1 его не задевают — проверено при планировании);
- тесты по общей команде зелёные — это итоговый прогон трека;
- `make check-fe` не запускается как критерий D1 (фронтенд не тронут), но может быть прогнан для контроля — он зелёный;
- итоговая проверка без остатка, см. «Cross-cutting».

## Оставлено T1

То, что DoD этапа C называет «убранным без остатка», но D1 сознательно не доделывает, потому что на это место бриф ставит новое:

| Что остаётся после D1 | Где | Почему не D1 |
|---|---|---|
| `Verdict` с CLEAN / SUSPICIOUS / INJECTION, `VERDICT_TO_LEVEL`, разбор одного слова в `LLMClassifier` (`_VALID`), ответ одним словом в `security-classifier.txt`, оценка `security_verdict` в `observer.py` и `infra/langfuse.py`, `StubGuard` и `guard_classifier_model` на `Verdict` | `app/agent/security/*`, `configs/prompts/security-classifier.txt`, `packages/testing` | Заменяется на `Decision`, structured output и `security_decision` одним изменением. Без SUSPICIOUS старый разбор и старый промпт разошлись бы |
| `Checkpoint.TOOL_CALL_ARG` и `Direction.OUTBOUND` без вызывающего кода | `app/agent/security/types.py` | T1 заводит точку `tool_call_arg` заново в `_run_and_check` |
| Ключ `security_preamble`, поле `PromptFragmentsConfig.security_preamble`, слот `security_preamble_section`, функция `render_security_preamble_section` | `configs/prompt_fragments.yaml`, `configs/prompts/system.txt`, `app/agent/config.py`, `app/agent/prompt_builder.py` | Остаётся только первый абзац; переименование в `trust_boundary_section` и дополнение про `<user_memory>` / `<knowledge_sphere>` — T1 |
| `include_security` у `load_prompt_fragments` и снятие меток при выключенном тумблере | `app/agent/config.py`, `main.py` | «Метки всегда» — новое поведение T1 |
| `guard is None` в адаптерах, guard не строится при `LLM_DEFENSE_ENABLED=false` | `tool_guards.py`, `subagents/*`, `main.py`, `mcp_server.py` | «Guard всегда, классификатор по тумблеру» — T1 |
| Контракт `check` с `history: Sequence[BaseMessage]`, `history_formatter.py` | `app/agent/security/guard.py`, `classifier.py`, `history_formatter.py` | `GuardHistory`, `signal_context`, `teacher_messages` — T1 |
| Заглушка вместо очистки у инструментов, кроме `execute_code` / `run_command`; `"verdict": "clean"` в `_log_guard_degraded` | `app/agent/tool_guards.py` | Очистка у всех и честное событие деградации — T1 |
| Слоты `tool_result`, `mcp_metadata` в `security.yaml` в старой формулировке, без PROTECTED | `configs/security.yaml` | Переписываются под новые вопросы точек — T1 |
| Комментарий к `llm_defense_enabled` в `Settings` | `app/config.py` | Правка вместе с новым смыслом тумблера — T1 |
| Новые типы `agent.egress.*`, `agent.state_change.*`; заглушки `packages/testing` под новый контракт | `packages/siem-contracts`, `packages/testing` | Новое — T1 |

## Cross-cutting

После четырёх фаз:

- `make check` зелёный; тесты по общей команде зелёные (бэкенд без известного красного теста, siem-service, executor, siem-contracts).
- Миграция проверена на чистой БД из контейнера: `upgrade` → `downgrade` → `upgrade`, `alembic check` без дрейфа.
- Итоговая проверка без остатка. Команда должна ничего не найти, кроме перечисленных исключений:

```bash
grep -rnE "canary|CANARY|corpus|Paired|PAIRED|FragmentDetector|FRAGMENT|RuntimeSecurityEnforcer|runtime_security|guard_tool_call_args|security_blocked|security_block|require_unblocked_thread|PROTECTED|DISCLOSABLE|hardening|security_redacted|original_detection_layer|redacted_user_facing|final_output_review|tool_call_cancelled|agent\.guard\.output|GUARD_OUTPUT|classifier_suspicious|stream_aborted" \
  backend/app backend/tests configs packages services --include=*.py --include=*.yaml --include=*.txt --include=*.toml
grep -nE "CANARY" .env.example .env.local.example docker-compose.yml
```

  Допустимые исключения: `backend/tests/canary/` (имя каталога smoke-тестов, решение 9), `EXECUTOR_CANARY_SECRET` в `services/executor/tests/runner/test_run_job.py`, английское «Paired with» в прозе `services/executor/tests/conftest.py` и `backend/tests/chat/conftest.py`, `backend/alembic/versions/a1e5c2d07f2b_add_security_blocked_to_thread_views.py` и новая миграция (история схемы), `__pycache__`. Вне зоны D1 и не проверяются здесь: `frontend/` (T2), `tools/security-scan`, `tools/eval-sec`, `scripts/langfuse_security_experiment.py` (T4), `doc/`. Остатки из раздела «Оставлено T1» (SUSPICIOUS, `security_preamble`) этой командой не ищутся и в отчёте перечисляются отдельно.

- В `summary.md` трека: решения планировщика 1–11 и свои; `## Follow-ups` — документы `doc/tech/` (`streaming.md`, `backend.md`, `agent-runtime.md`, `security/architecture.md`, `security-events.md`, `conventions/testing.md` § «Фейки LLM и guard»), которые описывают убранные механизмы, для этапа E; для оркестратора — пункт про T2 из решения 2.

## Open Questions

Нет открытых вопросов. Все развилки закрыты решениями 1–11 выше. Правка файлов T4 не нужна: `tools/security-scan` не импортирует бэкенд, mypy по нему правками D1 не задевается; его ожидание события `security_block` ломается только при живом запуске, а каталог удаляет T4.
