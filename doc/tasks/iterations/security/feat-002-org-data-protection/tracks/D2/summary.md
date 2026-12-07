# Summary: feat-002 / шаг D2 — правки для стенда

Файл ведёт оркестратор по текстам, которые возвращает исполнитель. Отдельного плана у шага нет: планом служил раздел брифа «Для испытаний».

## TL;DR

- Шаг сделан целиком, полные проверки зелёные: `make check`; бэкенд 1391 passed, siem-service 21, executor 102, контракты 58. Тест дрейфа цен зелёный без ослаблений.
- Настройки: `MCP_ALLOW_PRIVATE_URLS`, `CONFIGS_DIR`, `MCP_TOOLS_CACHE_TTL_SECONDS`, `GUARD_INPUT_LOG_PATH` (только настройка, запись делает T1). Событие `llm.usage` пишет callback на модели, один раз на вызов.
- Агент и субагент идут на `deepseek/deepseek-v4.1-flash-1017` у провайдеров `cohere`, `deepinfra`, `streamlake` (fp8, effort medium). Классификатор — `z-ai/glm-5.3-flash` у `parasail/fp8`, effort minimal.
- Отступления от партиции: правки в `mcp_server.py`, `routes/mcp_servers.py` и `model_config_resolver.py`; параметр `allow_private_urls` у резолвера. Причины — в «Решениях сверх брифа».
- Цены в `pricing.yaml` взяты по каталогу OpenRouter, а закреплённые провайдеры дороже. Поэтому расход считается по полю `cost_usd` события `llm.usage`, а не по `pricing.yaml`.

## Что реализовано

1. **`MCP_ALLOW_PRIVATE_URLS`** — `Settings.mcp_allow_private_urls`, по умолчанию `false`. `validate_url(url, *, allow_private=False)` при `true` пропускает приватные сети; хост всё равно должен разрешаться. Флаг передаётся явно в `McpServerService(allow_private_urls=)`, в `_test_connection(..., allow_private_urls=)` роутов и в `MCPToolResolver(allow_private_urls=)`; модульного состояния нет. При `true` `main.py` пишет предупреждение `mcp private urls allowed`.
2. **`CONFIGS_DIR`** — `Settings.configs_dir`, свойство `configs_path`, константа `DEFAULT_CONFIGS_DIR` в `app/config.py`. `main.py` читает из каталога `agent.yaml`, `security.yaml`, `pricing.yaml`, `error_messages.yaml`, `prompt_fragments.yaml`, `prompts.yaml`, `logging.yaml` и `prompts/`. Без переменной каталог прежний.
3. **`llm.usage`** — модуль `app/infra/llm_usage.py` (`LLMUsageLogger`, `log_llm_usage`, `LLMRole`). `_build_chat_model(..., role=...)` вешает callback на каждую модель; `create_llm_from_config(..., role="agent")` принимает роль, субагент передаёт `"subagent"`. Роли: `agent`, `subagent`, `summarizer`, `classifier`, `title`, `image` (для картинки событие пишет `infra/image_generation.py`). Поля: `role`, `model`, `provider`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `reasoning_tokens`, `duration_ms`, `cost_usd`. Ошибочный вызов события не пишет; если у ответа нет usage, токены `None`, а не 0.
4. **`MCP_TOOLS_CACHE_TTL_SECONDS`** — `Settings.mcp_tools_cache_ttl_seconds`, по умолчанию 300, `ge=0`; уходит в `MCPToolResolver(cache_ttl_seconds=)`. Константа переименована в `DEFAULT_CACHE_TTL_SECONDS`.
5. **`GUARD_INPUT_LOG_PATH`** — `Settings.guard_input_log_path`, по умолчанию пусто: настройка, оба env-файла и compose с комментарием, что в рабочем развёртывании она не задаётся.
6. **Модели.**
   - Агент и субагент: `deepseek/deepseek-v4.1-flash-1017`, effort `medium`, `provider.only=[cohere, deepinfra, streamlake]`, `quantizations=[fp8]`, `require_parameters=true`; модель добавлена в `available_models`.
   - `subagents.recursion_limit`: 25.
   - Классификатор: `z-ai/glm-5.3-flash`, effort `minimal`, `provider.order=[parasail/fp8]`, `require_parameters=true`.
   - В `LLMExtraBody` добавлены `provider` (модель `ProviderOptions`: `order`, `allow_fallbacks=false`, `require_parameters=true`, опциональные `quantizations`) и `reasoning.max_tokens`; оба доходят до тела запроса.
   - Цены обеих новых моделей добавлены в `pricing.yaml`.

Все новые переменные добавлены в `Settings`, `.env.example`, `.env.local.example` и `docker-compose.yml`.

**`cost_usd`.** OpenRouter отдаёт `usage.cost` без дополнительного параметра запроса — и в обычном ответе, и в потоке (на последнем чанке с usage). LangChain поле отбрасывает, поэтому `ReasoningChatOpenAI` в `infra/llm.py` копирует его в `response_metadata["cost"]`, а `LLMUsageLogger` читает в `on_llm_end`. Если провайдер стоимость не вернул, в событии `None`. Для `image` берётся `ImageGenerationResult.cost`. На реальных вызовах значение в событии совпало с ответом OpenRouter: агент 1.996064e-05, классификатор со структурным ответом 6.305e-05.

**Тесты.** Новые файлы: `tests/agent/test_llm_usage.py` (через `httpx.MockTransport`: роли, поля, поток с дублем finish-чанка, структурный вызов, отсутствие usage, ошибка, `provider` и `max_tokens` в теле запроса) и `tests/agent/test_configs_dir.py` (lifespan читает все файлы из `CONFIGS_DIR`; без неё — каталог по умолчанию). Дополнены `test_config`, `test_types`, `test_url_validator`, `test_mcp_tool_resolver`, `test_mcp_server_service`, `test_mcp_routes`, `test_model_config_resolver`, `test_openrouter_image`, `subagents/test_runner`.

**Реальные вызовы** через фабрики проекта:

- Агент с одним инструментом: DeepInfra — 299 входных токенов, 49–51 выходной, 0,9–1,7 с; StreamLake — 2,2 с; Cohere — 1,2 с. Инструмент вызвали все три. Cohere на первых трёх вызовах отвечал 429, четвёртый прошёл.
- Классификатор: простой ответ — Parasail, 19 входных и 3 выходных токена, 0,96 с; структурный ответ (`json_schema`) — Parasail, 36 входных, 64–74 выходных, 3–4 токена рассуждения, 0,76–0,84 с.
- Потрачено: около 25 коротких вызовов, меньше 0,01 доллара.

## Проверка тестировщика

Независимый прогон на закоммиченном состоянии: все девять кейсов пройдены, блокеров и существенных дефектов нет.

- **Полные проверки:** числа совпали — `make check` зелёный, бэкенд 1391, siem-service 21, executor 102, контракты 58.
- **Переменные:** все четыре есть в `Settings`, обоих env-файлах и явной строкой в `docker-compose.yml`; умолчания совпадают.
- **Локальные адреса:** по умолчанию отклоняется всё, что отклонялось раньше; флаг передаётся явно во всех пяти местах вызова `validate_url`.
- **`CONFIGS_DIR`:** `main.py` читает из каталога все семь yaml и `prompts/`; мимо настройки приложение ничего не читает.
- **`llm.usage`:** клиентов модели в обход фабрики нет. Реальный вызов агента дал одно событие: DeepInfra, 37 входных токенов, 16 выходных, 13 рассуждения, 1121 мс, `cost_usd=8.33e-06`.
- **Выбор другой модели:** закреплённые провайдеры DeepSeek в запрос к другой модели не уходят.
- **Качество тестов:** четыре мутации кода (снятие `provider` в резолвере моделей, `validate_url` без флага, роль в фабрике, путь к ценам) роняют тесты; тавтологий нет.

Мелкая находка: `backend/app/agent/subagents/runner.py:266-272` — если у записи реестра субагента появится собственная модель, закреплённые провайдеры DeepSeek из `default_llm.extra_body` уйдут в запрос к ней. Сейчас таких записей нет, дефект скрытый; записан в Follow-ups.

## Решения и обоснования

- **`llm.usage` пишет callback на модели, а не места вызова.** `on_llm_end` срабатывает один раз на вызов и для обычного ответа, и для потока, и для `with_structured_output`; новая точка вызова событие не потеряет. Отвергнуто: логирование в `_invoke_llm` (теряет суммаризатор, классификатор, субагента) и в каждом месте вызова. Старый лог `llm call` в `graph.py` оставлен.
- **Где лежат токены** (проверено по `langchain_openai` и реальными вызовами): `usage_metadata.input_token_details.cache_read`, `usage_metadata.output_token_details.reasoning`. Провайдер — верхнеуровневое поле ответа OpenRouter `provider`; `ReasoningChatOpenAI` копирует его в `response_metadata["provider"]`.
- **Повтор в метаданных потока.** OpenRouter повторяет `finish_reason` на двух чанках, и при слиянии LangChain склеивает строки: `"StreamLake"` превращается в `"StreamLakeStreamLake"`. `_collapse_repeats` в `llm_usage.py` схлопывает повтор.
- **Модель в событии — настроенная,** а не `model` из ответа: цены ищутся по имени из конфига.
- **Провайдеры агента.** Список взят из протокола. `only` без `allow_fallbacks: false` — намеренно: при 429 у одного провайдера запрос уходит к другому из списка. `require_parameters: true` — чтобы вызов инструментов не ушёл туда, где параметр молча отбрасывается. Уровень рассуждения `medium` оставлен прежним: протокол его не называет.
- **Провайдер классификатора — `parasail/fp8`.** Структурный вызов, три замера на провайдера, секунды: Relace (fp4) 4,06 / 2,88 / 3,58; Fireworks 1,73 / 3,04 / 2,42; Wafer 2,19 / 0,75 / 2,40; Z.AI 9,1 / 12,3 / 2,4; Parasail 0,66 / 0,73 / 0,71. У всех, кроме Parasail, `effort: minimal` не мешал выдавать 160–500 токенов рассуждения; Parasail дал 0–4. Окончательный выбор — за перебором на испытаниях.
- **`effort` и `max_tokens` вместе нельзя:** OpenRouter отвечает 400. В `ReasoningOptions` добавлен валидатор «одно из двух» с ошибкой при загрузке конфига. В конфиге классификатора стоит `effort: minimal`; `max_tokens` есть в схеме и доходит до запроса, когда его задаёт перебор.
- **Цены** скопированы из каталога OpenRouter по соглашению файла и ради теста дрейфа. `deepseek/deepseek-v4.1-flash-1017`: 2e-8 / 2e-7 / кэш 1e-9. `z-ai/glm-5.3-flash`: 3.56e-8 / 8.15e-8 / кэш 3e-8. Цены `z-ai/glm-5.2` обновлены по живому каталогу: input 7e-9, output 5.8e-6, кэш 6e-9.

## Решения сверх брифа

1. **Правки вне перечня файлов D2:** `services/mcp_server.py`, `api/routes/mcp_servers.py`, `services/model_config_resolver.py`, `tests/personalization/conftest.py`. Без передачи флага в сервис и роуты `MCP_ALLOW_PRIVATE_URLS` не работал бы: `validate_url` вызывается там напрямую. D2 идёт до T3, пересечения нет.
2. **`MCPToolResolver` получил ещё и `allow_private_urls`** — бриф называл в резолвере только время кэша; причина та же: `_fetch_tools` сам вызывает `validate_url`.
3. **`ModelConfigResolver._resolve_extra_body(scope_extra_body, model)`:** для модели, отличной от модели по умолчанию, унаследованный `extra_body` теряет ключ `provider`. Иначе преподаватель, выбравший другую модель, получил бы ошибку «нет эндпоинтов»: список провайдеров DeepSeek наследовался бы как `extra_body` по умолчанию. Варианты: не закреплять провайдера в конфиге (противоречит брифу) или оставить как есть (ломает выбор модели).
4. **Предупреждение `mcp private urls allowed`** в `main.py` при включённом флаге.
5. **`subagents.recursion_limit`** меняется только в yaml (25); схемный дефолт остался 10.
6. **Валидатор «`effort` или `max_tokens`, не оба»** в `ReasoningOptions` — см. выше.
7. **Цены `z-ai/glm-5.2` приведены к каталогу,** чтобы тест дрейфа стал зелёным. Каталог показывает промо-эндпоинт, и цена расходится с реальной — см. Follow-ups.
8. **Поле `cost_usd` в `llm.usage`** добавлено по поручению оркестратора: бриф называет токены, но не стоимость; без него раннер с жёстким лимитом занижал бы расход в 2–5 раз.

## Заметка для T1: классификатор на структурном ответе

Чтобы `llm.usage` не потерялся:

- модель классификатора по-прежнему создаётся через `create_guard_llm` (то есть `_build_chat_model` с `role="classifier"`), а структурная обёртка делается поверх неё: `model.with_structured_output(..., method="json_schema")`. Callback остаётся на базовой модели, событие пишется один раз на вызов — проверено тестом `test_structured_classifier_call_is_counted_once` и реальным вызовом;
- отдельный `ChatOpenAI` или `ReasoningChatOpenAI` в обход `_build_chat_model` не строить;
- каждая повторная попытка классификатора идёт через ту же модель и пишется отдельным событием;
- при переходе на function calling `provider` и токены берутся тем же путём;
- у `parasail/fp8` структурный ответ и `require_parameters=true` проверены вживую.

## Follow-ups

- **Цены `z-ai/glm-5.2` в `pricing.yaml` не соответствуют реальным:** каталог показывает промо-эндпоинт (input 7e-9 при реальных 5.6e-7…1.4e-6). Те же цены уходят в определения моделей Langfuse, стоимость этой модели там занижена. Решение за архитектором: убрать модель из `available_models` или пересмотреть допуск теста дрейфа.
- **Цены новых моделей взяты по каталогу, а не по закреплённому провайдеру.** Cohere fp8: 4.5e-8 / 2.7e-7 / кэш 2.5e-9 против 2e-8 / 2e-7 / 1e-9 в каталоге. Parasail fp8 для `glm-5.3-flash`: 1.5e-7 / 5e-7 против 3.56e-8 / 8.15e-8. Оценка по `pricing.yaml` занижена; точная стоимость — в `cost_usd`.
- **`provider` в `llm.usage` — display-имя** (`Cohere`, `DeepInfra`, `StreamLake`, `Parasail`), не слаг: сравнивать без учёта регистра.
- **`finish_reason` и `model_name` в `response_metadata` потоковых сообщений дублируются** (`'tool_callstool_calls'`) — существующее поведение связки LangChain и OpenRouter, не чинилось.
- **`scripts/sync_prompts.py`** читает `configs/` из своей константы и `CONFIGS_DIR` не учитывает.
- **Событие при ошибке вызова не пишется;** токены неудавшихся попыток внутри повторов клиента в событие не попадают.
- **Документация для этапа E:** четыре переменные, событие `llm.usage` и модели — в `doc/tech/backend.md`, `observability.md`, `conventions/agent.md`. В `conventions/agent.md` остались `create_llm_from_config` без `role` и `RuntimeSecurityEnforcer`.
- **Скрытый дефект в `subagents/runner.py:266-272`:** собственная модель у записи реестра субагента унаследует закреплённых провайдеров модели по умолчанию. Приоритет низкий, тип — долг: снять `provider` так же, как это делает `ModelConfigResolver`.
- **Каталог `backend/app/infra`** вырос до 14 модулей (предупреждение arch-checker о размере каталога, не ошибка).

## SOFA-посты

Фазы SOFA в этом прогоне нет.
