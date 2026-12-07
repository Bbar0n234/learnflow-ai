# Трек T1 «Защита» — итоги

Ведёт оркестратор по отчётам исполнителей: запись файлов-отчётов субагентам закрыта средой.

## TL;DR

- **Готова фаза T1.1 «Контракт»** — интерфейс защиты заморожен, все места вызова переведены на него. Остальные фазы (движок, признаки, метки, уровни доверия, узел инструментов, субагенты) впереди.
- Заморожены: типы `Decision`, `GuardResult` с полем `decided_by`, `GuardHistory`, `SignalContext`, `CheckedCall`, `ToolOrigin`; сигнатуры `check` и `async deny_unchecked`; фабрика `build_security_guard`; `render_call_content`; хелперы метки происхождения и `resolve_trust`; `StubGuard` с `responder`; оценка `security_decision` в Langfuse.
- **Движок пока переходный.** Классификатор отвечает одним словом, сбой пропускает (`PASS/fail_mode`) с событием деградации. Guard строится всегда, классификатор подключается по `LLM_DEFENSE_ENABLED`.
- **Отступления от раздела «Интерфейс для T3 и T4» плана:**
  - `deny_unchecked` асинхронный — поправка оркестратора по повторному ревью плана;
  - поле `SecurityMessages.check_unavailable` появилось на фазу раньше;
  - у `fetch_remote_metadata` нет параметра `allow_private_urls`: план описывал его неверно, сигнатура в коде — `(url, transport, api_key, timeout=30)`;
  - `guard_classifier_model` пока принимает строку, окончательная форма — в T1.2.

## Что реализовано

### T1.1 Контракт

- `security/types.py`: типы интерфейса, четвёртая точка `STATE_CHANGE`, константы `DECIDED_BY_*` и `deny_signal()`. Удалены `Verdict`, `VERDICT_TO_LEVEL`, `DetectionLayer`, `ClassifierResult`.
- `detectors/base.py`: `SignalAction`, `SignalOutcome`, протокол `inspect(content, SignalContext)`; `UnicodeDetector` переведён на него.
- `guard.py`: новый `check`, который не бросает исключений, и `deny_unchecked`.
- `classifier.py` и `history_formatter.py` принимают `GuardHistory`.
- `observer.py` и `infra/langfuse.py`: оценка `security_decision`; уровни наблюдения: `fail_mode` — ERROR, `BLOCK` — WARNING, остальное — DEFAULT.
- Новые модули `security/factory.py` и `security/content.py`, подпакет `agent/enforcement/` с `origin.py`.
- `main.py`: guard собирается фабрикой; `_validate_builtin_mcp` работает без `None` и решает по `Decision.BLOCK`.
- `tool_guards.py`: переименования, `history=None`, минимальный `SignalContext`.
- `services/mcp_server.py` (файл трека T3, механическая адаптация): `Decision.BLOCK`, `reason=result.decided_by`, поле лога `decision`.
- `packages/testing`: `StubGuard`, `guard_result`, `runtime().state`.

Публичные хелперы сверх плана: `content.canonical_args`, `observer.observation_level` и `SECURITY_SCORE_NAME`, `classifier.ClassifierAnswer` и `ClassifierUnparseableError`, `detectors.unicode.INVISIBLE_CHARS_SIGNAL`, `history_formatter.DEFAULT_HISTORY_CHARS`.

**Проверки после фазы:** ruff, mypy (311 файлов), lint-imports и arch_checker зелёные; тесты бэкенда — 1379, siem-service — 21, executor — 102, контракты — 58; smoke `test_app_boot` проходит при обоих значениях `LLM_DEFENSE_ENABLED`.

**Тесты.** Удалены по плану: `tests/security/test_history_formatter.py`, кейсы статуса SUSPICIOUS в тестах guard и observer, тест про историю на проверке результата инструмента. Сверх перечня удалён `test_check_sets_direction_from_checkpoint`: поля `GuardResult.direction` больше нет, `direction_of` проверяется в `test_types`. Остальное адаптировано; тесты сбоя в `test_guard` фиксируют переходное `PASS/fail_mode` и уйдут в T1.2.

**Автору тестов покрыть заново:** формат истории (хвост по символам, блок поручения, пустая история); `render_call_content` и `resolve_trust` по всем веткам; `origin_host`, `stamp_origin`, `read_origin`; `deny_unchecked`; `build_security_guard` при обоих значениях тумблера; `collect_deployment_secrets`.

## Решения и обоснования

- **Неразборчивый ответ классификатора бросает `ClassifierUnparseableError`,** а не возвращает «деградированный CLEAN». Guard ловит любое исключение и решает через `fail_mode` с причиной `unparseable` или `error`: любой сбой проходит через одну точку решения.
- **Коды невидимых символов для лога очистки** в `tool_guards` считаются через `invisible_codepoints`: в `GuardResult` больше нет `details`.
- **Из строки лога `tool_result injection blocked` убран `security_event=True`:** у неё не было `event_type`, а события защиты пишет только guard.
- **События guard уже носят имена полей из плана** (`decision`, `decided_by`, `signal`, `tool`, `server_id`). Уровни важности и поле `fail_mode` в событии деградации приводят в порядок T1.2 и T1.3.

## Решения сверх брифа

1. **`SecurityMessages.check_unavailable` добавлен в T1.1,** со значением по умолчанию «Проверка недоступна, повтори позже»: без него `deny_unchecked` не вернул бы контрактный `reason`. Вариант с константой в `guard.py` отклонён — появилась бы вторая копия текста.
2. **`ToolOrigin` неизменяемый** (`ConfigDict(frozen=True)`).
3. **Встроенные MCP-серверы проверяются на старте и при выключенном тумблере:** работает только детектор невидимых символов, остальное проходит с `classifier_off`. Прямое следствие правила «guard строится всегда».

## Follow-ups

- Полный lifespan приложения автотестом не покрыт: smoke собирает `create_app()` без lifespan. Пробел был и раньше; закрывает автор тестов или интеграционный прогон.
- В `backend/app/main.py:506` остался комментарий с номером старой итерации (`feat-011, T1.3`) — убрать при финальной фазе трека.

## SOFA-посты

Фазы SOFA в этом прогоне нет.
