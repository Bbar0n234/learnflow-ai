# Summary: feat-002 / трек D1 — снос старой защиты

Файл ведёт оркестратор по текстам, которые возвращают исполнители фаз.

## TL;DR

Трек выполнен: четыре фазы, старая защита убрана из бэкенда, пакетов и конфигов. Отступлений от плана нет; решения сверх плана — в разделе «Решения сверх брифа».

- **Проверки сообщения и ответа:** `RuntimeSecurityEnforcer`, точки `user_input` и `final_output`, потоковая проверка, SSE `security_block` и `final_output_review_*`, ворота автозаголовка.
- **Проверка аргументов в узле агента:** `guard_tool_call_args`, `StreamEventMapper`, SSE `tool_call_cancelled`, пометки `security_redacted` и поле `redacted` в API истории.
- **Блокировка треда:** колонка `thread_views.security_blocked` (миграция `89930d52aaec`), `require_unblocked_thread`, поле в API; три проверки записи через REST.
- **Защита промпта:** canary целиком, Paired, Fragment, корпус, абзацы сокрытия в преамбуле, запрет называть инструменты, граница PROTECTED / DISCLOSABLE, семь мёртвых типов событий.
- **Итог проверок:** `make check` зелёный; бэкенд 1342 passed, 1 deselected (тест живых цен, красный ещё на `develop`); siem-service 21; executor 102; контракты 58. Итоговый grep по бэкенду, пакетам, сервисам и конфигам пуст, кроме трёх допустимых совпадений.
- **Что осталось работать и что достаётся T1** — раздел «Состояние после D1».

## Что реализовано по фазам

### D1.1

Код: `runner.py`, `tracing.py`, `checkpoint_history.py`, `security/types.py`, `detectors/{canary,unicode}.py`, `configs/security.yaml`, `services/chat.py`, `main.py`; файл `runtime_security.py` удалён.

Тесты: удалён `tests/security/test_runtime_security.py`. В тестах раннера (`test_runner`, `test_runner_stream_contract`, `test_compaction_stream`, `test_stream_isolation`) убраны сборка enforcer и сценарии блокировки, потоковой проверки, проверки ответа и пост-проверки. `test_tracing` и `test_checkpoint_history` потеряли тесты удалённых методов. В чатовых тестах убраны кадры `security_block` и `final_output_review_*`, ворота заголовка и `test_title_trigger_classifies_every_runner_event_type`. Добавлены тест «заголовок запрашивается, даже если раннер выдал только `stream_started` и `cancelled`» и сквозной тест на проводе.

Проверки фазы (все с `UV_FROZEN=1`):

- `make check` зелёный;
- бэкенд: 1429 passed, 1 deselected (известный красный тест цен), 0 failed;
- siem-service: 21 passed;
- executor: 102 passed;
- `make test-contracts`: 72 passed;
- grep фазы по `backend/app`, `backend/tests`, `configs`, `packages` пуст (`security_blocked` в нём не встречается, он уходит в D1.3).

### D1.2

Код: `tool_guards.py` (удалены `guard_tool_call_args`, раннее возвращение по `security_redacted` и флаги на заглушке), `graph.py`, `subagents/graph.py`, `stream_events.py` (класс `StreamEventMapper` удалён, `TokenChunkMapper` остался), `runner.py` (без `event_mapper_factory`, `note_call_announced`, ветки и режима `updates`), `main.py`, `checkpoint_history.py` (без параметра `security_messages` и веток `security_redacted`), `SecurityMessages` и `security.yaml` (без `redacted_user_facing`), `Message`, `MessageOut`, `routes/chats.py` (без поля `redacted`).

Тесты: удалены сценарии среза вызовов, подмены текста истории и `tool_call_cancelled`, тесты маппера в `test_stream_events.py`; в `test_graph.py` последовательности точек без `TOOL_CALL_ARG`; флаги на заглушке заменены на `additional_kwargs == {}`. Ассерты про заглушку и очистку невидимых символов не ослаблены.

Проверки фазы (все с `UV_FROZEN=1`): `make check` зелёный; бэкенд 1410 passed, 1 deselected; siem-service 21; executor 102; контракты 72; grep фазы пуст.

### D1.3

Код: `models/thread_view.py`, `repositories/thread_view.py`, `services/chat_title.py`, `api/deps.py`, `api/routes/{messages,chats,user_memory,skill_context}.py`, `api/schemas/chats.py`, `services/{user_memory,sphere,skill_context}.py`, `agent/security/types.py`, `detectors/{canary,unicode}.py`, `configs/security.yaml`, миграция `backend/alembic/versions/89930d52aaec_drop_security_blocked_from_thread_views.py`.

Тесты: удалён `skill_context/test_skill_context_checkpoint.py`; убраны тесты блокировки, 403 на заблокированный тред, отказа записи по вердикту и установка guard в фикстурах; `test_types.py` без убранных точек.

Проверки фазы (все с `UV_FROZEN=1`): `make check` зелёный; бэкенд 1378 passed, 1 deselected; siem-service 21; executor 102; контракты 72.

Миграция проверена на `postgres:16-alpine`: `upgrade` со строкой `security_blocked=true` (тред цел, колонки нет) → `downgrade` (колонка вернулась со значением `false`) → `upgrade`; `alembic check` дрейфа не видит. Grep фазы пуст, кроме двух миграций и имени события агентского инструмента `skill_context_write`, которое к точкам защиты не относится.

### D1.4

Код: canary убран целиком — `CANARY_SECRET` из `config.py`, `.env.example` и `docker-compose.yml`; `canary_token` из `AgentContext`, раннера, `tool_guards`, графов и раннера субагента, `tools/subagents.py`, `prompt_builder` и `guard.check`; файлы `security/canary.py` и `detectors/canary.py` удалены. Удалены детекторы Paired и Fragment, `normalize.py`, `corpus.py`; из `types.py` — `DetectionLayer.CANARY/PAIRED/FRAGMENT`, три конфиг-класса и `SecurityConfig.detectors`. В `main.py` guard собирается один раз. В `security_preamble` остался первый абзац, `headers.canary_prefix` удалён, запрет называть инструменты в `system.txt` убран; из `security-classifier.txt` убраны `<disclosure_boundary>` и упоминания PROTECTED. В `security.yaml` убраны `detectors` и пункт `tool_call_arg`. Из `siem-contracts` убраны семь констант: пять `agent.guard.output.*`, `input.classifier_suspicious`, `runtime.canary.stream_aborted`. Из `StubGuard` убраны `canary_token`, `skip_classifier`, `observe`.

Тесты: удалены `test_canary_token.py` и `test_corpus.py`, остальные поправлены по перечню плана.

Проверки фазы (все с `UV_FROZEN=1`): `make check` зелёный; бэкенд 1342 passed, 1 deselected; siem-service 21; executor 102; контракты 58 — минус 14 от прежних 72, по два параметризованных теста на каждую из семи удалённых констант.

Итоговый grep по `backend/app backend/tests configs packages services` — три допустимых совпадения: английское «Paired with» в прозе (`backend/tests/chat/conftest.py:697`, `services/executor/tests/conftest.py:61`) и `EXECUTOR_CANARY_SECRET` — имя-приманка в тесте изоляции окружения executor (`services/executor/tests/runner/test_run_job.py:85`). `grep CANARY` по env-файлам и `docker-compose.yml` пуст.

## Проверка тестировщика

Независимый прогон на закоммиченном состоянии: блокеров и существенных дефектов нет.

- **Полные проверки:** числа совпали с отчётом исполнителя — `make check` зелёный, бэкенд 1342 passed и 1 deselected, siem-service 21, executor 102, контракты 58.
- **Остатки:** grep по списку DoD в бэкенде, пакетах, сервисах, конфигах, env-файлах, `docker-compose.yml` и `.github/` дефектов не нашёл. Все совпадения — либо история схемы (две миграции), либо несвязанные слова, либо оставленное T1.
- **Миграции с нуля** на чистом `postgres:16-alpine`: `upgrade` до head, `downgrade` на шаг, снова `upgrade`; `alembic check` дрейфа не видит.
- **Старт приложения** с полным lifespan в обоих положениях `LLM_DEFENSE_ENABLED` проходит. Автотеста на это нет — пробел был и до D1; передан T1.
- **Остающееся поведение** (проверка результата инструмента, проверка описаний MCP, заглушка без блокировки треда) покрыто тестами и зелёное.
- **Ослабления тестов** под снос не найдено: три теста удалены как дубли, их покрытие названо.

Мелкие находки, переданы T1 (его файлы):

- `backend/app/agent/tool_guards.py:159` — докстринг `guard_tool_result` упоминает fragment-детектор;
- `backend/app/agent/tool_guards.py:345` и `packages/testing/learnflow_testing/fakes.py:127` — формулировки «redaction» и «block» от старой логики;
- `configs/prompts/security-classifier.txt`, блоки `<boundary_model>` и `<calibration>` — остатки про исходящие точки;
- `Checkpoint.TOOL_CALL_ARG` и `Direction.OUTBOUND` без вызывающего кода.

## Состояние после D1

Вход для планировщика T1.

Работают три точки защиты, все на старом контракте `SecurityGuard.check(content, checkpoint, *, history: Sequence[BaseMessage] | None, trace_ctx) -> GuardResult` с `Verdict` CLEAN / SUSPICIOUS / INJECTION. Параметры `canary_token`, `skip_classifier`, `observe` из `check` ушли.

1. **`tool_result`:** `execute_tools_guarded` → `_run_and_check` → `guard_tool_result`, вызывается из `tools_node` главного графа и графа субагента.
   - Контракт: `guard_tool_result(message, guard, tool_result_stub, history)`.
   - Для `execute_code` и `run_command` невидимые символы вычищаются с повторной проверкой; для остальных срабатывание INJECTION заменяет результат заглушкой `redacted_tool_result`.
   - Заглушка без флагов, тред не блокируется, ход продолжается.
   - При `guard is None` проверка пропускается.
   - Деградация (`state_history_unreadable`, `unsupported_tools_output`) пишет критическое SIEM-событие.
2. **`mcp_metadata` при старте:** `_validate_builtin_mcp` в `main.py`; срабатывание исключает built-in MCP-сервер из реестра.
3. **`mcp_metadata` при регистрации и правке:** `mcp_server.py` (`guard_and_persist`, `update_and_reguard` → `_guard_blob`).

Механизмы внутри:

- единственный детерминированный детектор — `UnicodeDetector` (`applies_to` = `TOOL_RESULT`, `MCP_METADATA`; `inspect(buffer, ctx)`, `ctx` сейчас всегда `{}`);
- `LLMClassifier` отвечает одним словом; в `security.yaml` слоты `tool_result` и `mcp_metadata`;
- формат слота `checkpoints.<name>` в `security.yaml`: `classifier_enabled`, `description`, `specifics`; `messages.redacted_tool_result`;
- события SIEM пишет только `guard.py`: `agent.guard.input.deterministic_hit`, `agent.guard.input.classifier_injection`, `agent.guard.degraded` (в деградации по-прежнему `"verdict": "clean"`). В словаре остались `agent.guard.degraded`, `agent.guard.input.{classifier_injection,classifier_clean,deterministic_hit}`, `agent.runtime.path_denied` и семейства `auth.*`, `rate_limit.*`, `siem.*`;
- guard строится в `main.py` один раз при `LLM_DEFENSE_ENABLED=true` (`UnicodeDetector` + `LLMClassifier` + `GuardObserver`), иначе `None`; лежит в `app.state.security_guard`;
- промпт: `security_preamble` (один абзац в `<system_instructions>`), слот `security_preamble_section`, `render_security_preamble_section(fragments)`; гасимые ключи `user_installed_mcp`, обёртки `user_message`, `tool_output`, `untrusted_tool_description`;
- `StubGuard` в `packages/testing` повторяет `check` без убранных параметров.

Чего больше нет — T1 строит заново на новом контракте:

- точки `user_input` и `final_output`;
- точка `tool_call_arg` в узле агента: `Checkpoint.TOOL_CALL_ARG` и `Direction.OUTBOUND` остались в `types.py` без вызывающего кода, пункта в `security.yaml` нет;
- проверки записи через REST;
- блокировка треда и колонка `security_blocked`;
- пометки скрытых сообщений и поле `redacted` в API;
- SSE `security_block`, `final_output_review_*`, `tool_call_cancelled`, режим `"updates"`;
- canary, Paired, Fragment, корпус;
- типы событий `agent.guard.output.*`, `classifier_suspicious`, `canary.stream_aborted`; `agent.egress.*` и `agent.state_change.*` ещё не заведены.

Оставлено T1 по плану D1: `Verdict` с SUSPICIOUS и ответ классификатора одним словом, оценка `security_verdict`, имена `security_preamble*`, параметр `include_security`, проверки `guard is None`, заглушка вместо очистки у прочих инструментов, тексты слотов `tool_result` и `mcp_metadata`.

## Решения и обоснования

### D1.1

- **Задача генерации заголовка создаётся до цикла по событиям раннера** (решение 4 плана). Вариант «создавать на первом событии любого типа» отвергнут: тот же эффект с лишней веткой. Следствие: готовый заголовок теперь уходит в поток после первого события раннера (обычно `stream_started`), а не после первого текста. Тесты `test_auto_title_relay.py` пересчитаны.
- **`AgentRunSpan._enabled` и параметр `enabled` оставлены.** План убирает у `AgentRunSpan` только `security_messages`, а `enabled` остаётся в сигнатуре, которую строят тесты.
- **`_NoOpSpan.score_trace` удалён** вместе с `score`: единственный вызывающий ушёл.
- **`last_message_id` в раннере удалён.** Его читал только enforcer, остаток стал бы мёртвой переменной (F841).
- **`Checkpoint.USER_INPUT` и `FINAL_OUTPUT` как «произвольная точка» в тестах** (`test_guard`, `test_classifier`, `test_observer`, `canary/test_llm_seam_canary`) заменены на `TOOL_RESULT` (входящая) и `TOOL_CALL_ARG` (исходящая). Направление и конфиг этих точек сохранены, смысл ассертов прежний. Эти файлы в перечне плана не названы, но без правки не собирались.

### D1.2

- **`StreamEventMapper` удалён целиком** (решение 1 плана): без `tool_call_cancelled` его `updates()` всегда возвращал пустой список. Вариант «оставить пустой класс» отвергнут как мёртвый код.
- **`Message.redacted`, `MessageOut.redacted` и передача в `routes/chats.py` убраны** (решение 2 плана): поле выставлялось только ветками `security_redacted`. Фронтенд читает его как необязательное, поэтому отсутствие поля равно `false`.
- **`canary_token` остался в сигнатурах** `guard_tool_result`, `execute_tools_guarded` и раннера: canary уходит в D1.4, и его читают до последней фазы.
- **Тест `test_sanitizing_does_not_buy_a_payload_a_pass...` пока использует `FragmentDetector`**; он остаётся до D1.4. Его ассерт о заглушке сохранён.

### D1.3

- **Миграция сгенерирована `make migration` без ручных правок:** `downgrade` сам несёт `server_default=text('false')` и `nullable=False`, откат на непустой таблице проходит.
- **`install_sphere_service` в `sphere/conftest.py` стала фикстурой, возвращающей store.** Без `guard` вызывать установщик повторно незачем; вариант «оставить установщик без аргумента» отвергнут как пустая обёртка. В `test_sphere_api.py` аннотации заменены на `BaseStore`.
- **`test_put_sphere_clean_verdict_persists_content` удалён** как дубль round-trip тестов.
- **`_title_write_blocked` встроен** в раннюю отсечку `chat_title._run`: `thread_view is None or title != DEFAULT_CHAT_TITLE`.

### D1.4

- **`GuardObserver.observe(enabled=)` удалён** вместе с ранним выходом: после удаления параметра `observe` из `check` его никто не передавал.
- **Протокол `DeterministicDetector.inspect(buffer, ctx)` не менялся:** guard передаёт `{}`, параметр `ctx` остаётся под нужды T1.
- **Тест повторной проверки после санитизации в `test_tool_guards.py` переписан** с Fragment на `UnicodeDetector` плюс классификатор INJECTION: первая проверка останавливается на Unicode, а вердикт INJECTION может дать только повторная проверка очищенного текста. Смысл ассерта тот же.

## Решения сверх брифа

### D1.1

1. **Правки `detectors/paired.py` и `detectors/fragment.py` в D1.1.** Они перечисляли `USER_INPUT` и `FINAL_OUTPUT` в `applies_to`, и без правки модули не импортируются. Файлы удаляются в D1.4, поэтому правка минимальная: убраны только эти элементы. Оставить до D1.4 нельзя, потому что удаление членов enum ломает импорт.
2. **Удалён `test_a_run_blocked_before_the_graph_leaves_no_state_behind`.** Раннего выхода из-за блокировки больше нет. Очистка состояния отмены остаётся покрыта тестами `test_a_completed_run_leaves_no_cancellation_state_behind` и `test_precancelled_thread_emits_cancelled_event_and_no_text`.
3. **В `test_runner_stream_contract.py` убраны `test_reasoning_does_not_reach_the_output_guard` и `test_text_still_reaches_the_output_guard`**: они проверяли только enforcer. Тест reasoning-only хода оставлен без ассерта про review-события, с проверкой, что текста нет.
4. **Комментарий в `packages/testing/learnflow_testing/fakes.py`** про mid-stream `FINAL_OUTPUT` переписан без упоминания точки. Сигнатуры `StubGuard` не тронуты (D1.4).
5. **`test_auto_title_stream.py`: тест блокировки первого события заменён** сквозным тестом «заголовок запрошен, но за терминальным `cancelled` ничего не идёт».
6. **Комментарии без логики** в `tool_guards.py`, `test_llm_defense_toggle.py`, `test_guard.py` переписаны: они ссылались на `runtime_security.py`.

### D1.2

1. Из `_ScriptedGraph` в `test_runner_stream_contract.py` убран параметр `then`: он обслуживал только удалённый тест среза вызовов.
2. Правки `backend/tests/subagents/test_graph.py`, `subagents/conftest.py` и устаревшего комментария в `chat/conftest.py` вне перечня плана, но по сносу.
3. Заглушка `guard_tool_result` в тестах проверяется через `additional_kwargs == {}`, а не через отсутствие отдельных ключей.

### D1.3

1. `app.state.security_guard = None` в `personalization/conftest.py` оставлен: его читает `routes/mcp_servers.py`. В `skill_context/conftest.py` строка убрана: там её никто не читает.
2. `test_generate_title_leaves_chat_untouched_when_guard_rejects` стал единственным случаем «заголовок уже не заглушка»; параметризованный `test_generate_title_skips_write_when_the_chat_changes_mid_call` сведён к случаю переименования.
3. Имя события агентского инструмента `skill_context_write` (`agent_events.py`, `tools/skill_context.py`, `subagents/runner.py`, два теста) не тронуто: это не точка защиты. Итоговая проверка grep его исключает.
4. Исполнитель фазы по ошибке выполнил `git rm --cached` и `git reset -q` на одном удаляемом тест-файле. Оркестратор проверил: индекс пуст, файл удалён только в рабочем дереве, последствий нет.

### D1.4

1. Сентинел «`A if cond else B`» в `test_event_vocabulary_contract.py` опирался на `agent.guard.output.deterministic_hit`. `guard.py` теперь эмитит константу напрямую, сентинел стал «прямая константа». Ветка `IfExp` в резолвере теста эмиссией больше не покрыта.
2. `PREAMBLE_MARKER` в `tests/security/conftest.py` заменён на фразу первого абзаца преамбулы.
3. В `security-classifier.txt` формулировки `levels` и `boundary_model`, державшиеся на «protected material», переписаны без него; формат ответа одним словом не менялся.
4. В слоте `mcp_metadata` в `security.yaml` оставлено предложение про имитацию имён внутренних инструментов и скрытые императивы; предложение про SUSPICIOUS, державшееся на PROTECTED, удалено.
5. В `test_event_processor.py` и `test_observer.py` `"canary"` и `DetectionLayer.CANARY` заменены на `unicode`.

## Follow-ups

Документы, которые описывают убранные механизмы (для этапа E; в D1 не правятся):

- `doc/tech/streaming.md`: `security_block`, `final_output_review_*`, ворота автозаголовка.
- `doc/tech/backend.md`, `doc/tech/agent-runtime.md`: `RuntimeSecurityEnforcer`, точки `user_input` и `final_output`, потоковая проверка хвоста.
- `doc/security/architecture.md`, `doc/tech/security-events.md`: точки `user_input`, `final_output`, события вывода.
- `doc/tech/conventions/testing.md` § «Фейки LLM и guard»: упоминания enforcer и ожиданий `skip_classifier` / `observe` на mid-stream.

- `doc/tech/streaming.md`: событие `tool_call_cancelled`, updates-канал, `StreamEventMapper`.
- `doc/tech/agent-runtime.md`, `doc/security/architecture.md`: проверка `tool_call_arg` в узле агента, `security_redacted`, пометки скрытых сообщений.
- `doc/tech/conventions/testing.md` § «Фейки LLM и guard»: `SelectiveGuard` под `TOOL_CALL_ARG`.

- `doc/tech/backend.md`, `doc/security/architecture.md`, `doc/tech/streaming.md`: блокировка треда, проверки записи через REST, 403 на заблокированный тред.

- Ветка `IfExp` в резолвере `test_event_vocabulary_contract.py` не покрыта эмиссией; T1 может вернуть сентинел, если снова появится выбор типа события по условию.

Для T2: поле `security_blocked` из ответов чатов ушло; ветки `message.redacted` в `MessageItem.tsx` и поле `redacted?` в `shared/api/chats.ts` мертвы — бэкенд поле больше не отдаёт.

## SOFA-посты

Фазы SOFA в этом прогоне нет.
