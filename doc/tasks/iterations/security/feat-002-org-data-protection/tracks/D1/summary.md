# Summary: feat-002 / трек D1 — снос старой защиты

Файл ведёт оркестратор по текстам, которые возвращают исполнители фаз.

## TL;DR

Выполнены фазы D1.1 (проверки сообщения и ответа), D1.2 (проверка аргументов в узле агента, пометки скрытых сообщений) и D1.3 (блокировка треда, проверки записи через REST); D1.4 впереди.

- Удалён `RuntimeSecurityEnforcer` (`app/agent/runtime_security.py`) и всё, что он порождал в раннере: проверка `user_input` до графа, потоковая проверка хвоста, проверка ответа в конце, пара `final_output_review_*`, пост-проверка `inspect_in_graph`, все `security_block`.
- Из `AgentRunSpan` и `AgentRunTracer` убраны `score`, `finalize_blocked`, `record_mid_stream_hit` и параметр `security_messages`; из `CheckpointHistory` — `latest_redaction` и `InGraphSecurityHit`.
- Из `Checkpoint` убраны `USER_INPUT` и `FINAL_OUTPUT`, из `security.yaml` — одноимённые пункты; автозаголовок стартует сразу, без ожидания «прошедшего» события.
- `guard_tool_call_args` и срез вызовов удалены вместе с `StreamEventMapper`, `event_mapper_factory` и режимом `"updates"` в раннере; SSE `tool_call_cancelled` больше не шлётся.
- Пометки `security_redacted`, `original_detection_layer` и текст `redacted_user_facing` сняты, поле `redacted` убрано из API истории. Заглушка результата инструмента осталась, но без флагов; тред не блокируется.
- Колонка `thread_views.security_blocked` убрана миграцией `89930d52aaec`; блокировка треда снесена целиком: репозиторий, ворота `require_unblocked_thread`, поле в API, `_title_write_blocked`. Три проверки записи через REST (инструкции, сфера знаний, контекст скилла) и их точки `Checkpoint` удалены.
- Отступлений от плана нет; решения сверх плана — в разделе «Решения сверх брифа».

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

Для T2: поле `security_blocked` из ответов чатов ушло; ветки `message.redacted` в `MessageItem.tsx` и поле `redacted?` в `shared/api/chats.ts` мертвы — бэкенд поле больше не отдаёт.

## SOFA-посты

Фазы SOFA в этом прогоне нет.
