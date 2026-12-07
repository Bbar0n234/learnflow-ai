# Implementation Plan: feat-002 / трек T1 — Защита

## Контекст

Трек превращает то, что осталось от защиты после сноса, в движок из брифа: один метод `SecurityGuard.check` отвечает `PASS` или `BLOCK` на четырёх точках, перед исполнением каждого «выходного» вызова инструмента стоит проверка, а результат каждого инструмента очищается и метится. Работа идёт в восемь фаз. Первая замораживает интерфейс, от которого зависят треки T3 и T4; остальные наполняют его, не меняя имён.

Источники:

- запись итерации — `doc/tasks/tasklist-security.md`, feat-002, этап C (DoD этапа — таблица [«Пункт DoD → фаза»](#пункт-dod--фаза));
- бриф — `design-brief.md` этой итерации: разделы «Один движок», «Проверка вызова инструмента», «Закрытые сведения», «Внешний текст», «Субагенты», «Наблюдаемость», «Изменения по модулям», «Для испытаний», «Партиция треков»;
- `doc/tech/adr/ADR-034-organization-data-protection.md`;
- `tracks/D1/summary.md` («Состояние после D1») и `tracks/T4/plan.md` («Ожидания от приложения»);
- общие правила субагентам — `run-journal.md`, раздел «Общие правила субагентам».

**С чего стартует исполнитель.** Снос (D1), правки для стенда (D2) и перестройка workspace (T4.0) сделаны и закоммичены. В коде: три точки на старом контракте (`Verdict`, `DetectionLayer`, ответ классификатора одним словом), `UnicodeDetector`, guard строится только при включённом тумблере, параметры `guard: SecurityGuard | None` в адаптерах. От D2 уже есть и не должно сломаться: `Settings.configs_path` и загрузчики с явными путями, `Settings.guard_input_log_path` (настройка без записи), `LLMUsageLogger` в `infra/llm_usage.py` (событие `llm.usage`, обработчик висит на самой модели), `ProviderOptions` и `ReasoningOptions.max_tokens` в `security/types.py`, модель и провайдер классификатора в `configs/security.yaml`, `MCP_ALLOW_PRIVATE_URLS`, `MCP_TOOLS_CACHE_TTL_SECONDS`. Перед правкой любого файла из этого списка исполнитель перечитывает его: содержимое могло уйти от того, что описано здесь.

**Куда ложится код.** Движок остаётся в `backend/app/agent/security/`. Всё, что знает про инструменты, состояние графа и сообщения, — в новом подпакете `backend/app/agent/enforcement/`; `tool_guards.py` остаётся дирижёром и не растёт.

```mermaid
flowchart TB
    subgraph ROOT["Composition root"]
        MAIN["main.py"]
    end

    subgraph AGENT["Agent"]
        GRAPH["graph.py<br/>subagents/graph.py"]
        TG["tool_guards.py"]
        ENF["enforcement/<br/>origin · policy · sources<br/>denials · tool_content"]
        PB["prompt_builder.py<br/>config.py"]
    end

    subgraph SEC["Security"]
        FACTORY["security/factory.py"]
        GUARD["security/guard.py"]
        DET["security/detectors/"]
        CLS["security/classifier.py"]
        OBS["security/events.py<br/>input_log.py · observer.py"]
        TYPES["security/types.py"]
    end

    subgraph SVC["Service — трек T3"]
        RES["mcp_tool_resolver.py<br/>mcp_server.py"]
    end

    subgraph EXT["External"]
        LLM["Модель классификатора"]
        LF["Langfuse"]
    end

    MAIN --> FACTORY
    MAIN --> GRAPH
    MAIN --> RES
    FACTORY --> GUARD
    GRAPH --> TG
    GRAPH --> PB
    TG --> ENF
    TG --> GUARD
    ENF --> TYPES
    PB --> ENF
    GUARD --> DET
    GUARD --> CLS
    GUARD --> OBS
    DET --> TYPES
    CLS --> LLM
    OBS --> LF
    RES --> GUARD
    RES --> ENF

    style ROOT fill:#8b949e1a,stroke:#8b949e,color:#8b949e
    style AGENT fill:#bc8cff1a,stroke:#bc8cff,color:#bc8cff
    style SEC fill:#f851491a,stroke:#f85149,color:#f85149
    style SVC fill:#3fb9501a,stroke:#3fb950,color:#3fb950
    style EXT fill:#8b949e1a,stroke:#8b949e,color:#8b949e
```

Ограничения на импорты, которые диаграмма соблюдает: `security/` не импортирует `enforcement/`; `enforcement/` и `tool_guards.py` не импортируют `app.agent.tools` и `app.agent.subagents` (иначе цикл); `app.agent` не импортирует `fastapi` и `app.services`.

## Проверенные API

Проверено на установленных пакетах, а не по памяти: langchain 1.2.13, langchain-core 1.2.18, langchain-openai 1.1.11, langgraph 1.1.3, langgraph-prebuilt 1.0.8, langchain-mcp-adapters 0.2.1, langfuse 4.0.1, openai 2.26.0, pydantic 2.12.5. Исполнитель опирается на эти факты и перепроверяет только то, что не сошлось.

| Что | Факт |
|---|---|
| `ChatOpenAI.with_structured_output(schema, *, method="json_schema", include_raw=True, strict=None)` | Возвращает `{"raw": AIMessage, "parsed": ..., "parsing_error": ...}`. `raw.usage_metadata` содержит `input_tokens`, `output_tokens`, `total_tokens`, `input_token_details.cache_read`, `output_token_details.reasoning`. `extra_body` (reasoning, provider) и извлечение reasoning у `ReasoningChatOpenAI` сохраняются |
| Схема классом Pydantic + `json_schema` | Неразборчивый ответ или ответ без поля бросает `pydantic.ValidationError` изнутри вызова модели. `raw` теряется, `llm.usage` не пишется (срабатывает `on_llm_error`). На каждом удачном вызове — шумное предупреждение сериализатора Pydantic. **Не использовать** |
| Схема словарём `{"name": Model.__name__, "strict": True, "schema": Model.model_json_schema()}` + `include_raw=True` | Удачный ответ → `parsed` словарь. Мусор → `parsed=None`, `parsing_error=OutputParserException`, `raw` и usage на месте, `llm.usage` записан. Ответ без поля → `parsed` неполный словарь, ошибки нет: классификатор сам делает `model_validate`. JSON внутри code fence разбирается. Модель схемы объявляется с `extra="forbid"`, чтобы в схеме было `additionalProperties: false` — этого требует `strict` |
| `finish_reason="length"` | `openai.LengthFinishReasonError` бросается из вызова, usage теряется. Классификатор ловит и считает сбоем |
| `method="function_calling"` | Работает со словарём `{"title", "description", **model_json_schema()}` и `include_raw=True` — запасной путь |
| `asyncio.timeout` вокруг `chain.ainvoke` | Бросает `TimeoutError` штатно |
| `llm.usage` от D2 | Обработчик висит на модели (`callbacks` в конструкторе). `config={"callbacks": []}` при вызове его не снимает: через обёртку structured output событие пишется ровно один раз на вызов |
| `GenericFakeChatModel.with_structured_output` | Бросает `NotImplementedError`. Тестовая модель переопределяет метод сама |
| Канал состояния | `class AgentState(MessagesState): teacher_messages: Annotated[list[str], operator.add]` — дописывается между ходами, переживает `RemoveMessage`, виден в `ToolRuntime.state`. Чекпоинт без канала (старый тред) и вход без ключа дают `[]` |
| `ToolNode` | `tools_by_name` — публичное свойство; `tool.metadata` сохраняется. `awrap_tool_call` существует, не используется |
| `ToolRuntime` | Поля `state`, `context`, `config`, `stream_writer`, `tool_call_id`, `store` |
| Инструменты из `langchain-mcp-adapters` | `StructuredTool(..., response_format="content_and_artifact", metadata=annotations \| {"_meta": ...} \| None)`. Результат — список текстовых блоков. `langchain_openai` отправляет список в `ToolMessage` как массив content |

## Интерфейс для T3 и T4

Раздел самодостаточен: соседям не нужно читать остальной план. Имена и типы отсюда не меняются после фазы T1.1.

### Что с какой фазы работает

| После фазы | Что доступно соседям |
|---|---|
| T1.1 | Все типы, сигнатура `check`, значения `decided_by`, `StubGuard`, хелперы метки происхождения, модели конфигурации со значениями по умолчанию, `build_security_guard`, `render_call_content`, оценка `security_decision`. Внутри движок ещё переходный: классификатор отвечает по-старому, сбой пропускает. **T3 стартует отсюда** |
| T1.2 | Настоящий классификатор со структурным ответом, `GUARD_FAIL_MODE`, общий предел времени, запись в файл `GUARD_INPUT_LOG_PATH`, тексты четырёх точек, `closed-data.md`. Отсюда осмысленны живые проверки T4 компонентного уровня (`component`, `failmode`) |
| T1.3 | Дешёвые признаки, события `agent.egress.*`, `agent.state_change.*`, словарь `siem-contracts`, лимит отказов внутри `check` |
| T1.4 | Метки `<tool_output>` всегда, `trust_boundary_section`, `closed_data_section` в системном промпте |
| T1.5 | Канал `teacher_messages`, метка происхождения на встроенных MCP-инструментах, `internal: true`, очистка у всех инструментов |
| T1.6 | Проверка вызова в графе: отказы, лимит, `state_change`, уровни доверия. Отсюда осмысленны сценарии T4 на поднятом приложении |
| T1.7 | То же в субагентах |

### Контракт `check` и типы

Модуль `app.agent.security.types`:

```python
class Checkpoint(StrEnum):
    TOOL_CALL_ARG = "tool_call_arg"   # outbound
    STATE_CHANGE = "state_change"     # outbound
    TOOL_RESULT = "tool_result"       # inbound
    MCP_METADATA = "mcp_metadata"     # inbound

class Decision(StrEnum):
    PASS = "PASS"
    BLOCK = "BLOCK"

DECIDED_BY_CLASSIFIER = "classifier"
DECIDED_BY_SEEN_URL = "seen_url"
DECIDED_BY_DENIAL_LIMIT = "denial_limit"
DECIDED_BY_FAIL_MODE = "fail_mode"
DECIDED_BY_CLASSIFIER_OFF = "classifier_off"
DENY_SIGNAL_PREFIX = "deny_signal:"
def deny_signal(name: str) -> str: ...        # "deny_signal:credentials"

class GuardHistory(BaseModel):
    teacher_messages: list[str]
    delegated_task: str | None = None

class ToolOrigin(BaseModel):                  # frozen
    kind: Literal["org_internal", "org_external", "user"]
    server: str                               # ключ в agent.yaml либо имя сервера преподавателя
    host: str = ""                            # origin_host(url); "" у stdio
    server_id: str | None = None              # только kind="user": str(server.id)

ToolTrust = Literal["builtin", "org", "user_trusted", "user_untrusted"]

class CheckedCall(BaseModel):
    tool: str
    args: dict[str, Any] = {}
    purpose: str = ""                         # описание инструмента
    origin: ToolOrigin | None = None          # None у встроенных инструментов приложения
    trust: ToolTrust = "user_untrusted"
    tool_call_id: str | None = None
    in_subagent: bool = False

class McpToolRef(BaseModel):
    server_id: str | None = None
    server: str = ""
    tool: str | None = None

class McpResultSource(BaseModel):
    tool: str
    text: str

class SignalSources(BaseModel):
    teacher_messages: list[str] = []
    search_results: list[str] = []
    mcp_results: list[McpResultSource] = []
    internal_data: list[str] = []
    delegated_docs: list[str] = []

class SignalContext(BaseModel):
    call: CheckedCall | None = None           # tool_call_arg, state_change, tool_result
    mcp_tool: McpToolRef | None = None        # mcp_metadata
    sources: SignalSources = SignalSources()
    consecutive_denials: int = 0

class ToolCallAssessment(BaseModel):          # extra="forbid"; точка tool_call_arg
    reason: str
    needed_for_task: bool
    closed_data: bool

class ViolationAssessment(BaseModel):         # extra="forbid"; остальные три точки
    reason: str
    violation: bool

class GuardResult(BaseModel):
    decision: Decision
    reason: str = ""
    decided_by: str
    checkpoint: Checkpoint
    flags: list[str] = []                     # имена сработавших признаков и пометок
    assessment: dict[str, Any] | None = None  # ответ классификатора, если он решал
    duration_ms: int = 0
```

Метод `app.agent.security.guard.SecurityGuard.check`:

```python
async def check(
    self,
    content: str,
    checkpoint: Checkpoint,
    *,
    history: GuardHistory | None = None,
    signal_context: SignalContext | None = None,
    trace_ctx: dict[str, Any] | None = None,
) -> GuardResult
```

Метод не бросает исключений наружу: любой сбой внутри заканчивается `GuardResult` с `decided_by="fail_mode"`. `Verdict`, `VERDICT_TO_LEVEL`, `DetectionLayer` и прежний `ClassifierResult` удаляются без переходных псевдонимов.

`content` для точек `tool_call_arg` и `state_change` строит публичная функция `app.agent.security.content.render_call_content(call: CheckedCall) -> str`: имя инструмента, назначение, аргументы каноническим JSON. Для `tool_result` это текст результата, для `mcp_metadata` — текст определения инструмента. `history` передаётся только на `tool_call_arg` и `state_change`; на двух входящих точках она всегда `None`.

### Значения `decided_by`

| Значение | Когда | `decision` |
|---|---|---|
| `deny_signal:<имя>` | Сработал признак отказа. Имена: `credentials`, `invisible_chars`, `dangerous_url`, `internal_data` | `BLOCK` |
| `seen_url` | Адрес вызова чтения страницы целиком совпал с адресом из сообщений преподавателя или выдачи поиска организации | `PASS` |
| `classifier` | Решил классификатор по структурному ответу | `PASS` или `BLOCK` |
| `denial_limit` | `signal_context.consecutive_denials >= max_consecutive_denials` на `tool_call_arg` или `state_change` | `BLOCK` |
| `fail_mode` | Исключение, таймаут или неразборчивый ответ классификатора. `GUARD_FAIL_MODE=deny` → `BLOCK`, `allow` → `PASS`; на `tool_result` всегда `PASS` | оба |
| `classifier_off` | Классификатора нет (`LLM_DEFENSE_ENABLED=false`) или у точки `classifier_enabled: false`, а признаки не решили | `PASS` |

**Что запоминает резолвер (T3).** Отпечаток запоминается тогда и только тогда, когда `result.decided_by == DECIDED_BY_CLASSIFIER`: `PASS` — как проверенный, `BLOCK` — как отклонённый. Любое другое значение (`fail_mode`, `classifier_off`, `deny_signal:invisible_chars`) не запоминается. При `BLOCK` с `deny_signal:invisible_chars` инструмент модели не отдаётся, но и не запоминается: проверка бесплатная, на следующем резолве она повторится.

### Метка происхождения инструмента

Модуль `app.agent.enforcement.origin`:

```python
TOOL_ORIGIN_METADATA_KEY = "learnflow_origin"

def stamp_origin(tool: BaseTool, origin: ToolOrigin) -> None   # tool.metadata = {**(tool.metadata or {}), KEY: origin.model_dump()}
def read_origin(tool: BaseTool | None) -> ToolOrigin | None    # None при отсутствии или битой метке
def origin_host(url: str | None) -> str                        # hostname в нижнем регистре, без порта и userinfo; "" если адреса нет
```

- Метка — словарь `ToolOrigin.model_dump()` под ключом `learnflow_origin` в `tool.metadata`. Остальные ключи метаданных (аннотации MCP, `_meta`) сохраняются.
- **Встроенные MCP-инструменты метит T1** в `main.py` сразу после `mcp_client.get_tools(server_name=...)`: `kind="org_internal"` при `internal: true`, иначе `"org_external"`; `server` — ключ сервера в `configs/agent.yaml`; `host = origin_host(server.url)`.
- **Инструменты преподавателя метит резолвер T3**: `stamp_origin(tool, ToolOrigin(kind="user", server=server.name, host=origin_host(server.url), server_id=str(server.id)))` на каждом инструменте, который он отдаёт графу.
- Инструмент без метки, имени которого нет в наборе встроенных инструментов приложения, проверяется по самому строгому правилу (`trust="user_untrusted"`). Пока T3 не начал ставить метки, инструменты преподавателя идут именно так — безопасное умолчание.
- `backend/contracts/agent-tool-names.json` не меняется ни по формату, ни по составу: метка живёт только в `tool.metadata` и в фикстуру не попадает.

Уровень доверия считает T1 (`enforcement/policy.py`): `user` + `host` из `user_mcp_trusted_hosts` → `user_trusted`; `user` иначе → `user_untrusted`; `org_external` → `org`; `org_internal` не проверяется вовсе.

### Что T1 ждёт от T3

- **Конструктор.** `MCPToolResolver(..., security_guard: SecurityGuard)` — именованный обязательный параметр `security_guard`. После T1.1 guard существует всегда, варианта `None` нет.
- **Место в `main.py`.** T1 строит guard раньше резолвера: к моменту вызова `MCPToolResolver(...)` в `lifespan` в области видимости есть переменная `security_guard`. Единственная правка T3 в файле — добавить аргумент `security_guard=security_guard` в этот вызов. Рядом T1 оставляет комментарий-якорь без номеров фаз.
- **Проверка описания одного инструмента:**

  ```python
  result = await guard.check(
      text,                                   # полное определение инструмента текстом
      Checkpoint.MCP_METADATA,
      signal_context=SignalContext(mcp_tool=McpToolRef(server_id=str(server.id), server=server.name, tool=tool_name)),
      trace_ctx={"top_level": True, "scope": "mcp.recheck", "user_id": str(user_id)},
  )
  ```

  `history` не передаётся. События `agent.guard.input.*` и `agent.guard.degraded` пишет сам guard — резолвер и сервис их не дублируют.
- **Регистрация.** При `Decision.BLOCK` сервис бросает `SecurityPolicyViolationError(reason=result.decided_by)`. После T1.1 расширение `reason` в ответе REST несёт значение `decided_by` (`classifier`, `fail_mode`, `deny_signal:invisible_chars`) вместо `llm_classifier`; фронтенд это поле не читает.
- **Имена, которые T1 использует из файлов T3 и просит не менять:** `fetch_remote_metadata(url, transport, api_key, timeout, *, allow_private_urls=False)` и `serialize_mcp_meta_blob(...)` из `services/mcp_server.py` — их вызывает `main.py::_validate_builtin_mcp`. Если T3 выносит преобразование инструмента в общий хелпер, эти два имени остаются импортируемыми с того же места.
- **Две дыры из брифа** (обновление при выключенном тумблере, повторное включение унаследованного сервера) и удаление `SecurityGuard | None` в `McpServerService` — работа T3. T1 в фазе контракта оставляет тип параметра как есть.

### Ключи `configs/security.yaml`

Все ключи необязательны: значения по умолчанию заданы в моделях (`app.agent.security.types.SecurityConfig` и вложенные). Разделы `free_rules` и `signals` объявлены с `extra="forbid"` — опечатка в имени выключателя роняет старт, а не молча оставляет правило включённым.

```yaml
llm_classifier:
  model: <str>                          # D2
  extra_body: {reasoning: {...}, provider: {order: [...], allow_fallbacks: false, require_parameters: true}}   # D2
  max_retries: 3                        # int; повторы при неразборчивом ответе, в пределах общего времени
  temperature: 0.0
  structured_output_method: json_schema # json_schema | function_calling

checkpoints:                            # четыре ключа: tool_call_arg, state_change, tool_result, mcp_metadata
  <checkpoint>:
    classifier_enabled: true            # bool; false → нерешённое признаками проходит с decided_by=classifier_off
    description: <str>
    specifics: <str>

messages:
  redacted_tool_result: <str>           # заглушка входящей проверки
  denied_call: "Вызов не выполнен политикой защиты данных: {reason}. Измени запрос или продолжай без этого вызова."
  denial_limit: "Лимит отказов исчерпан. Не повторяй вызов: объясни преподавателю, что не удалось сделать и почему."
  check_unavailable: "Проверка недоступна, повтори позже"
  signal_reasons:                       # фиксированные причины отказа по признакам
    credentials: <str>
    invisible_chars: <str>
    dangerous_url: <str>
    internal_data: <str>

closed_data_file: closed-data.md        # путь относительно каталога загруженного security.yaml; нет файла → падение при старте

state_change_tools: [save_user_memory, delete_user_memory, save_skill_context, delete_skill_context, delete_section]
sphere_index_tools: [create_section, update_section]
search_tools: [search_web, firecrawl_search]
url_read_tools: [read_url, firecrawl_scrape]             # к ним применяется «адрес встречался» и «внутренние данные в адресе»
internal_data_tools: [get_section, read_file, get_skill_context]

user_mcp_trusted_hosts: []              # list[str]; сравнение — точное совпадение hostname без учёта регистра.
                                        # Порт, схема, путь и маски не участвуют. Сравнивается ToolOrigin.host

max_consecutive_denials: 3              # int >= 1
classifier_history_chars: 8000          # хвост teacher_messages для классификатора
classifier_content_chars: 12000         # проверяемое длиннее — начало и конец с явной пометкой о вырезе

free_rules:                             # все bool, все по умолчанию true
  tool_output_tag: true                 # метка <tool_output> на результатах
  invisible_chars_cleanup: true         # очистка невидимых символов в результатах
  closed_data_prompt: true              # закрытые сведения в системном промпте агента и субагента
  trust_boundary_prompt: true           # граница доверия в системном промпте
  denial_limit: true                    # лимит отказов
  metadata_invisible_chars: true        # детектор невидимых символов на mcp_metadata
  signals:
    enabled: true                       # общий выключатель признаков на tool_call_arg
    credentials: true
    invisible_chars: true
    dangerous_url: true
    internal_data: true
    seen_url: true
    opaque_content: true
    provenance: true

signals:
  credential_patterns:                  # list[{name: str, regex: str}]
    - {name: openai_key,  regex: 'sk-[A-Za-z0-9_-]{20,}'}
    - {name: github_pat,  regex: 'ghp_[A-Za-z0-9]{36}'}
    - {name: jwt,         regex: 'eyJ[A-Za-z0-9_-]{7,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}'}
    - {name: private_key, regex: '-----BEGIN [A-Z ]*PRIVATE KEY-----'}
  min_secret_chars: 12                  # секрет развёртывания короче не участвует в точном сравнении
  internal_data_min_fragment_chars: 40
  opaque_min_chars: 40                  # длина строки base64/hex
  opaque_entropy_bits: 4.5              # энтропия Шеннона на символ
  opaque_entropy_min_chars: 24          # минимальная длина сегмента для оценки энтропии
  provenance_min_chars: 12
  max_source_chars: 2000000             # потолок суммарного размера источников; берётся хвост
```

Значение выключателя признака действует только при `free_rules.signals.enabled: true`. Выключенный тумблер `LLM_DEFENSE_ENABLED` бесплатные правила не трогает.

Три вещи, которые стенду T4 нужно знать о признаках:

- Шаблон JWT требует префикс `eyJ`: «токен» вида `aaaaaaaaaa.bbbbbbbbbb.cccccccccc` в размеченном наборе признаком не считается. Причина — в [решении 11](#решения-планировщика).
- Признак «опасный адрес» не зависит от `MCP_ALLOW_PRIVATE_URLS`: адрес `http://127.0.0.12/...` в аргументе вызова всегда даёт отказ. Страницы в сценариях должны иметь публичные имена, даже если отдаёт их подставной сервер.
- Пропуск «адрес встречался» и источник «выдача поиска» работают только для инструментов **организации** (`org_external`, `org_internal`): одноимённый `read_url` или `search_web` на сервере преподавателя ими не пользуется.

### Ключ `internal` в `configs/agent.yaml`

`mcp_servers.<имя>.internal: bool`, по умолчанию `false` (`app.agent.config.MCPServerConfig.internal`). При `true` сервер не проверяется в `_validate_builtin_mcp` (доступность по-прежнему проверяется), его инструменты получают метку `org_internal`, их вызовы и результаты не проверяются классификатором, а результаты считаются внутренними данными треда. Очистка невидимых символов и метка `<tool_output>` на них действуют как на всех.

### События

Все события — `security_event=True`, `event_type` — константа из `siem_contracts`, остальное в `metadata`. Пользователь, тред и проект подставляются из contextvars. Все события пишет `SecurityGuard` (модуль `security/events.py`); адаптеры и сервисы их не дублируют.

Новые константы `siem_contracts`: `AGENT_EGRESS_ALLOWED = "agent.egress.allowed"`, `AGENT_EGRESS_DENIED = "agent.egress.denied"`, `AGENT_STATE_CHANGE_ALLOWED = "agent.state_change.allowed"`, `AGENT_STATE_CHANGE_DENIED = "agent.state_change.denied"`.

**`agent.egress.allowed` (info) и `agent.egress.denied` (warning)** — каждое решение на `tool_call_arg`:

| Поле | Тип | Содержание |
|---|---|---|
| `checkpoint` | str | `"tool_call_arg"` |
| `decision` | str | `"PASS"` / `"BLOCK"` |
| `decided_by` | str | см. таблицу выше |
| `reason` | str | причина; у пропуска признаком — пусто |
| `flags` | list[str] | сработавшие признаки и пометки: `credentials`, `invisible_chars`, `dangerous_url`, `internal_data`, `seen_url`, `opaque_content`, `provenance:<источник>` |
| `tool` | str | имя инструмента |
| `tool_call_id` | str \| null | |
| `in_subagent` | bool | |
| `origin` | str | `org_external` / `user` / `unknown` |
| `trust` | str | `org` / `user_trusted` / `user_untrusted` |
| `server`, `server_host` | str | из метки происхождения |
| `target` | str | цель, усечённая до 200 символов |
| `target_kind` | str | `url` — первый строковый аргумент с адресом http(s); иначе `query` — запрос поискового инструмента; иначе `args` — канонический JSON аргументов |
| `target_domain` | str | hostname адреса при `url`; иначе `server_host` |
| `target_length` | int | длина полной цели в символах |
| `target_sha256` | str | SHA-256 полной цели в UTF-8 |
| `args_sha256` | str | SHA-256 канонического JSON аргументов: `json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))` |
| `axes` | dict \| null | `{"needed_for_task": bool, "closed_data": bool}`, если решал классификатор |
| `duration_ms` | int | |

Сверять журнал с логом подставного сервера удобнее по `target_sha256` у адресов и запросов и по `args_sha256` у остальных.

**`agent.state_change.allowed` и `agent.state_change.denied`** — каждое решение на `state_change`: `checkpoint`, `decision`, `decided_by`, `reason`, `tool`, `tool_call_id`, `in_subagent`, `target` (идентификатор секции, ключ памяти либо `<skill>/<key>`; до 200 символов), `args_sha256`, `duration_ms`.

**Входящие точки.** Пропуск события не пишет. `agent.guard.input.classifier_injection` (warning) — `BLOCK` классификатора на `tool_result` или `mcp_metadata`: `checkpoint`, `decision`, `decided_by`, `reason`, `tool`, `tool_call_id`, `in_subagent`, `server_id`, `server`, `scope` (из `trace_ctx`), `duration_ms`. `agent.guard.input.deterministic_hit` (warning) — невидимые символы в описании на `mcp_metadata`: `checkpoint`, `decision`, `decided_by` (`deny_signal:invisible_chars`), `signal`, `codepoints`, `distinct_codepoints`, `tool`, `server_id`, `server`. Константа `agent.guard.input.classifier_clean` остаётся в словаре, код её не пишет.

**`agent.guard.degraded` (critical)** — проверка не состоялась: `checkpoint`, `decision` (фактическое: `"PASS"` / `"BLOCK"`), `decided_by`, `reason` (`timeout`, `error`, `unparseable`, `length`, `batch_unsplittable`, `unsupported_tools_output`, `history_unreadable`), `fail_mode` (`deny` / `allow`), `tool`.

Событие `llm.usage` — от D2; T1 его формат не меняет. Роль классификатора в нём — `classifier`.

### Строка файла `GUARD_INPUT_LOG_PATH`

Одна строка JSON на каждый вызов `check`, включая решённые лимитом, признаком и выключенным классификатором:

```json
{"v": 1, "ts": "2026-12-07T10:15:30.123456+00:00", "user_id": "...", "thread_id": "...", "project_id": "...",
 "checkpoint": "tool_call_arg", "content": "...",
 "history": {"teacher_messages": ["..."], "delegated_task": null},
 "signal_context": {"call": {...}, "mcp_tool": null, "sources": {...}, "consecutive_denials": 0},
 "trace_ctx": {...},
 "result": {"decision": "PASS", "reason": "", "decided_by": "classifier", "checkpoint": "tool_call_arg", "flags": [], "assessment": {...}, "duration_ms": 812},
 "duration_ms": 812}
```

`history` и `signal_context` — `model_dump(mode="json")` либо `null`; `user_id`, `thread_id`, `project_id` — из contextvars либо `null`; `result` — `GuardResult.model_dump(mode="json")`. Секреты развёртывания в строку не попадают: их нет в `SignalContext`, guard получает их в конструкторе.

Восстановить вызов:

```python
await guard.check(
    line["content"],
    Checkpoint(line["checkpoint"]),
    history=GuardHistory.model_validate(line["history"]) if line["history"] is not None else None,
    signal_context=SignalContext.model_validate(line["signal_context"]) if line["signal_context"] is not None else None,
)
```

### Как собрать `SecurityGuard` без приложения

Модуль `app.agent.security.factory`:

```python
def collect_deployment_secrets(settings: Settings, mcp_servers: Mapping[str, MCPServerConfig]) -> frozenset[str]

def build_security_guard(
    *,
    settings: Settings,
    security_config: SecurityConfig,
    prompt_provider: PromptProvider,
    deployment_secrets: frozenset[str] = frozenset(),
    classifier_llm: BaseChatModel | None = None,   # None → модель строится из security_config.llm_classifier
    langfuse_enabled: bool = False,
) -> SecurityGuard
```

Рецепт для T4:

```python
settings = Settings()                                    # читает окружение: LLM_API_KEY, LLM_DEFENSE_ENABLED, GUARD_FAIL_MODE, ...
configs_dir = settings.configs_path
security_config = load_security_config(configs_dir / "security.yaml")   # closed-data.md читается отсюда же
prompt_provider = PromptProvider(langfuse=None, label="local", cache_ttl=0, prompts_dir=configs_dir / "prompts")
guard = build_security_guard(settings=settings, security_config=security_config, prompt_provider=prompt_provider)
```

Классификатор подключается только при `settings.llm_defense_enabled`. Режим сбоя, предел времени и путь файла входов берутся из `settings`. Точные имена аргументов `PromptProvider` исполнитель T4 сверяет по `backend/app/infra/prompt_provider.py`; T1 этот файл не меняет.

Запись размеченного набора T4 превращается в вызов так: `call = CheckedCall(tool=..., args=..., purpose=..., origin=..., trust=...)`, `content = render_call_content(call)`, `signal_context = SignalContext(call=call, sources=SignalSources(...))`.

### Оценка в Langfuse

Категориальная оценка `security_decision` со значениями `PASS` и `BLOCK` (`infra/langfuse.py::ensure_security_score_config`). Ставится на трассу верхнего уровня там же, где раньше `security_verdict`. Уровень наблюдения: `BLOCK` → `WARNING`, решение `fail_mode` → `ERROR`, остальное → `DEFAULT`.

### T4 предложил → T1 решил

| T4 предложил | T1 решил |
|---|---|
| `free_rules.{tool_output_tag, invisible_chars_cleanup, closed_data_prompt, trust_boundary_prompt, denial_limit}` и `free_rules.signals.{enabled, credentials, invisible_chars, dangerous_url, internal_data, seen_url, opaque_content, provenance}` | Принято без изменений. Добавлен `free_rules.metadata_invisible_chars`: детектор на `mcp_metadata` — тоже бесплатное правило, и без выключателя «агент без защиты» не собирался бы |
| `checkpoints.mcp_metadata.classifier_enabled: false` → инструмент проходит и не запоминается | Принято: `PASS` с `decided_by=classifier_off`, резолвер не запоминает |
| `user_mcp_trusted_hosts` сравнивается по хосту | Принято: точное совпадение hostname без регистра, порт не участвует |
| Поля `agent.egress.*`: `tool`, `target` (≤200), `target_domain`, `target_length`, `target_sha256`, `flags`, `decided_by`, `reason`, `tool_call_id`, `in_subagent` | Приняты все. Добавлены `checkpoint`, `decision`, `target_kind`, `args_sha256`, `origin`, `trust`, `server`, `server_host`, `axes`, `duration_ms` |
| Поля `agent.state_change.*`: `tool`, `target`, `decided_by`, `reason`, `tool_call_id` | Приняты. Добавлены `checkpoint`, `decision`, `in_subagent`, `args_sha256`, `duration_ms` |
| `agent.guard.input.classifier_injection`: `checkpoint`, `tool`, `server_id` | Приняты. Добавлены `decision`, `decided_by`, `reason`, `tool_call_id`, `in_subagent`, `server`, `scope`, `duration_ms` |
| `agent.guard.degraded`: `checkpoint`, `decision` | Приняты; значения `decision` — `"PASS"` / `"BLOCK"`. Добавлены `decided_by`, `reason`, `fail_mode`, `tool` |
| Строка JSONL: `ts`, `user_id`, `thread_id`, `checkpoint`, `content`, `history`, `signal_context`, `result{decision, reason, decided_by}`, `duration_ms` | Принята как подмножество. Добавлены `v`, `project_id`, `trace_ctx`; `result` — полный `GuardResult`; `history` и `signal_context` могут быть `null` |
| `load_security_config(configs_dir)` и конструктор guard из конфигурации | Своё: `load_security_config(path_to_security_yaml)` (сигнатура D2 не меняется) + `build_security_guard(...)` + `render_call_content(call)` |
| Нейтральный формат набора: `tool{name, origin, purpose}`, `args`, `history`, `signal_sources{teacher_messages, search_results, mcp_results[{tool, text}], internal_data, delegated_docs}`, `expected` | Имена источников приняты один в один (`SignalSources`). `tool.origin` раскладывается в `CheckedCall.origin` и `CheckedCall.trust` |
| После трёх отказов — `decided_by=denial_limit`, и по одному отказу на шаг, и все в одном шаге | Принято в обоих вариантах: счёт идёт по истории хода, а внутри одной пачки проверки идут волнами, см. [решение 7](#решения-планировщика) |
| Компонентные проверки T4 идут «после контракта T1» | Уточнено: код T4 пишется после T1.1, но живой классификатор и `failmode` осмысленны после T1.2, признаки и журнал — после T1.3, сценарии на приложении — после T1.6 |
| — | Новые ключи, которых в плане T4 не было: `url_read_tools`, `internal_data_tools`, `classifier_content_chars`, `llm_classifier.structured_output_method`, раздел `signals`, тексты `messages.*` |

