# Summary: feat-002 / трек D1 — снос старой защиты

Файл ведёт оркестратор по текстам, которые возвращают исполнители фаз.

## TL;DR

Выполнена фаза D1.1 (проверки сообщения и ответа); D1.2–D1.4 впереди.

- Удалён `RuntimeSecurityEnforcer` (`app/agent/runtime_security.py`) и всё, что он порождал в раннере: проверка `user_input` до графа, потоковая проверка хвоста, проверка ответа в конце, пара `final_output_review_*`, пост-проверка `inspect_in_graph`, все `security_block`.
- Из `AgentRunSpan` и `AgentRunTracer` убраны `score`, `finalize_blocked`, `record_mid_stream_hit` и параметр `security_messages`; из `CheckpointHistory` — `latest_redaction` и `InGraphSecurityHit`.
- Из `Checkpoint` убраны `USER_INPUT` и `FINAL_OUTPUT`, из `security.yaml` — одноимённые пункты; автозаголовок стартует сразу, без ожидания «прошедшего» события.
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

## Решения и обоснования

### D1.1

- **Задача генерации заголовка создаётся до цикла по событиям раннера** (решение 4 плана). Вариант «создавать на первом событии любого типа» отвергнут: тот же эффект с лишней веткой. Следствие: готовый заголовок теперь уходит в поток после первого события раннера (обычно `stream_started`), а не после первого текста. Тесты `test_auto_title_relay.py` пересчитаны.
- **`AgentRunSpan._enabled` и параметр `enabled` оставлены.** План убирает у `AgentRunSpan` только `security_messages`, а `enabled` остаётся в сигнатуре, которую строят тесты.
- **`_NoOpSpan.score_trace` удалён** вместе с `score`: единственный вызывающий ушёл.
- **`last_message_id` в раннере удалён.** Его читал только enforcer, остаток стал бы мёртвой переменной (F841).
- **`Checkpoint.USER_INPUT` и `FINAL_OUTPUT` как «произвольная точка» в тестах** (`test_guard`, `test_classifier`, `test_observer`, `canary/test_llm_seam_canary`) заменены на `TOOL_RESULT` (входящая) и `TOOL_CALL_ARG` (исходящая). Направление и конфиг этих точек сохранены, смысл ассертов прежний. Эти файлы в перечне плана не названы, но без правки не собирались.

## Решения сверх брифа

### D1.1

1. **Правки `detectors/paired.py` и `detectors/fragment.py` в D1.1.** Они перечисляли `USER_INPUT` и `FINAL_OUTPUT` в `applies_to`, и без правки модули не импортируются. Файлы удаляются в D1.4, поэтому правка минимальная: убраны только эти элементы. Оставить до D1.4 нельзя, потому что удаление членов enum ломает импорт.
2. **Удалён `test_a_run_blocked_before_the_graph_leaves_no_state_behind`.** Раннего выхода из-за блокировки больше нет. Очистка состояния отмены остаётся покрыта тестами `test_a_completed_run_leaves_no_cancellation_state_behind` и `test_precancelled_thread_emits_cancelled_event_and_no_text`.
3. **В `test_runner_stream_contract.py` убраны `test_reasoning_does_not_reach_the_output_guard` и `test_text_still_reaches_the_output_guard`**: они проверяли только enforcer. Тест reasoning-only хода оставлен без ассерта про review-события, с проверкой, что текста нет.
4. **Комментарий в `packages/testing/learnflow_testing/fakes.py`** про mid-stream `FINAL_OUTPUT` переписан без упоминания точки. Сигнатуры `StubGuard` не тронуты (D1.4).
5. **`test_auto_title_stream.py`: тест блокировки первого события заменён** сквозным тестом «заголовок запрошен, но за терминальным `cancelled` ничего не идёт».
6. **Комментарии без логики** в `tool_guards.py`, `test_llm_defense_toggle.py`, `test_guard.py` переписаны: они ссылались на `runtime_security.py`.

## Follow-ups

Документы, которые описывают убранные механизмы (для этапа E; в D1 не правятся):

- `doc/tech/streaming.md`: `security_block`, `final_output_review_*`, ворота автозаголовка.
- `doc/tech/backend.md`, `doc/tech/agent-runtime.md`: `RuntimeSecurityEnforcer`, точки `user_input` и `final_output`, потоковая проверка хвоста.
- `doc/security/architecture.md`, `doc/tech/security-events.md`: точки `user_input`, `final_output`, события вывода.
- `doc/tech/conventions/testing.md` § «Фейки LLM и guard»: упоминания enforcer и ожиданий `skip_classifier` / `observe` на mid-stream.

Для T2: ветки `message.redacted` в `MessageItem.tsx` и поле `redacted?` в `shared/api/chats.ts` станут мёртвыми после D1.2.

## SOFA-посты

Фазы SOFA в этом прогоне нет.
