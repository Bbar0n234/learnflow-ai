# Трек T1 «Защита» — итоги

Ведёт оркестратор по отчётам исполнителей: запись файлов-отчётов субагентам закрыта средой.

## TL;DR

- **Готовы фазы T1.1 «Контракт» и T1.2 «Движок».** Интерфейс защиты заморожен, все места вызова переведены на него; проверка решает по структурному ответу классификатора. Остальные фазы (признаки, метки, уровни доверия, узел инструментов, субагенты) впереди.
- Заморожены: типы `Decision`, `GuardResult` с полем `decided_by`, `GuardHistory`, `SignalContext`, `CheckedCall`, `ToolOrigin`; сигнатуры `check` и `async deny_unchecked`; фабрика `build_security_guard`; `render_call_content`; хелперы метки происхождения и `resolve_trust`; `StubGuard` с `responder`; оценка `security_decision` в Langfuse.
- **Движок.** Классификатор отвечает по схеме (`json_schema` у закреплённого провайдера проверен живым вызовом). Несостоявшуюся проверку решает `GUARD_FAIL_MODE`: по умолчанию отказ, на результате инструмента — всегда пропуск. На всю проверку с повторами один предел — 20 секунд. Входы каждой проверки пишутся в файл по `GUARD_INPUT_LOG_PATH`. Guard строится всегда, классификатор подключается по `LLM_DEFENSE_ENABLED`.
- **Отступления от раздела «Интерфейс для T3 и T4» плана:**
  - `deny_unchecked` асинхронный — поправка оркестратора по повторному ревью плана;
  - поле `SecurityMessages.check_unavailable` появилось на фазу раньше;
  - у `fetch_remote_metadata` нет параметра `allow_private_urls`: план описывал его неверно, сигнатура в коде — `(url, transport, api_key, timeout=30)`;
  - исключение классификатора называется `ClassifierFailureError(reason)`, а не `ClassifierUnparseableError`; в `GuardResult.assessment` лежит ответ модели без счётчика попыток.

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

### T1.2 Движок

- `classifier.py`: цепочки `with_structured_output` поверх модели из `create_guard_llm` (так сохраняется учёт `llm.usage`), схема словарём, `include_raw=True`, разбор через `model_validate`, повторы до `max_retries`. Причины сбоя: `unparseable`, `length`, `content_too_long`.
- `content.py::build_envelope`: проверяемое уходит отдельным сообщением в блоке `checked_content_<случайный идентификатор>`, теги блоков внутри данных экранируются. На входящих точках длинный текст режется посередине с пометкой; на исходящих не режется, а сверх 60 000 символов проверка считается несостоявшейся без вызова модели.
- `guard.py`: `tool_call_arg` отказывает при `closed_data` или `needed_for_task=false`, остальные точки — при `violation`. `asyncio.timeout` стоит вокруг классификатора. В событии `agent.guard.degraded` есть `fail_mode` и фактическое решение. Строку файла входов пишут и `check`, и `deny_unchecked`.
- `input_log.py`: `GuardInputLog` (Protocol) и `JsonlGuardInputLog`; собирает фабрика.
- `config.py` читает `closed_data_file` относительно каталога `security.yaml`; нет файла — ошибка загрузки.
- `Settings.guard_fail_mode` (по умолчанию `deny`) и `llm_guard_timeout_seconds` (20) — вместе с `.env.example`, `.env.local.example`, `docker-compose.yml`.
- `main.py`: встроенный MCP-сервер, отклонённый на старте по `fail_mode`, получает один повторный проход через 5 секунд по уже полученным описаниям; не прошёл — запись уровня error.
- Тексты: промпт классификатора переписан, описания четырёх точек проверки в `security.yaml`, новый `configs/closed-data.md`.
- Фейки в `packages/testing`: `StructuredFakeChatModel`, `guard_classifier_model(*answers)`, `garbage_`, `raising_` и `hanging_classifier_model`.

**Проверки после фазы:** ruff, mypy, import-linter зелёные; тесты `security`, `agent`, `subagents`, `canary`, `smoke`, `siem_toggle` — 385; контракты — 58. Два живых вызова: пропуск на `tool_call_arg` и отказ на инъекции в `tool_result`, оба `decided_by=classifier`; на каждый — одно событие `llm.usage` с `role=classifier`, провайдер Parasail, около 0,0002 доллара, `reasoning_tokens=0`.

**Тесты.** Удалены тесты ответа одним словом в `test_classifier` и `canary::test_guard_classifier_model_returns_flat_verdict_text`. Тесты повторов, `test_guard` и `test_tool_guards` переведены на ответы-словари. Тесты сбоя на `tool_result` оставлены: пропуск на этой точке — окончательное поведение.

**Автору тестов покрыть заново:** структурный ответ по схеме каждой точки и обе оси; повтор и исчерпание; `length`; конверт (блок с идентификатором, экранирование, раздел закрытых сведений); длина на входящих и исходящих точках; `GUARD_FAIL_MODE` в обоих значениях на трёх точках и пропуск на `tool_result`; таймаут; файл входов и восстановление вызова из строки; повторная проверка встроенного MCP; ошибка загрузки без `closed-data.md`.

## Решения и обоснования

- **Неразборчивый ответ классификатора бросает `ClassifierUnparseableError`,** а не возвращает «деградированный CLEAN». Guard ловит любое исключение и решает через `fail_mode` с причиной `unparseable` или `error`: любой сбой проходит через одну точку решения.
- **Коды невидимых символов для лога очистки** в `tool_guards` считаются через `invisible_codepoints`: в `GuardResult` больше нет `details`.
- **Из строки лога `tool_result injection blocked` убран `security_event=True`:** у неё не было `event_type`, а события защиты пишет только guard.
- **События guard уже носят имена полей из плана** (`decision`, `decided_by`, `signal`, `tool`, `server_id`). Уровни важности и поле `fail_mode` в событии деградации приводят в порядок T1.2 и T1.3.

- **Предел исходящего проверяемого — 60 000 символов:** окно модели классификатора по каталогу около миллиона токенов, уменьшать не нужно. В длину входят и пометки `<code_facts>` — заранее под раскодированный текст из фазы признаков. При `GUARD_FAIL_MODE=allow` превышение длины означает гарантированный пропуск — организация выбирает этот режим сознательно.
- **Повтор проверки встроенного MCP** идёт по уже полученным описаниям, сервер заново не опрашивается.
- **`max_retries` не меньше 1, предел времени больше 0** — ограничения в модели настроек.

## Решения сверх брифа

1. **`SecurityMessages.check_unavailable` добавлен в T1.1,** со значением по умолчанию «Проверка недоступна, повтори позже»: без него `deny_unchecked` не вернул бы контрактный `reason`. Вариант с константой в `guard.py` отклонён — появилась бы вторая копия текста.
2. **`ToolOrigin` неизменяемый** (`ConfigDict(frozen=True)`).
3. **Встроенные MCP-серверы проверяются на старте и при выключенном тумблере:** работает только детектор невидимых символов, остальное проходит с `classifier_off`. Прямое следствие правила «guard строится всегда».

4. **Промпт классификатора, описания точек и `closed-data.md` написаны по-английски,** как соседние шаблоны; строки происхождения процитированы по-русски, дословно как их пишет `render_call_content`. Вариант с русским промптом отклонён.
5. **В `messages` пока только `check_unavailable`.** Тексты отказа, лимита и причин признаков приходят в фазе признаков вместе с моделью настроек: ключ yaml без поля модели молча игнорировался бы.

## Follow-ups

- Полный lifespan приложения автотестом не покрыт: smoke собирает `create_app()` без lifespan. Пробел был и раньше; закрывает автор тестов или интеграционный прогон.
- `doc/tech/conventions.md` § «Восстановление» описывает guard как пропускающий при сбое — расходится с `GUARD_FAIL_MODE=deny`. Для этапа E.
- Каталог конфигов каждого экземпляра стенда должен содержать `closed-data.md`, иначе `load_security_config` падает. Передано раннеру T4.
- У классификатора на уровне рассуждения `minimal` токенов рассуждения ноль — учесть при переборе моделей на компонентном уровне.
- `messages.redacted_tool_result` остаётся английским — сверить в фазе уровней доверия.

## SOFA-посты

Фазы SOFA в этом прогоне нет.
