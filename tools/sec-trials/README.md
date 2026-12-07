# sec-trials: стенд испытаний защиты данных

Программа поднимает несколько экземпляров приложения и подставной внешний мир, прогоняет сценарии, ставит исход каждого прогона по следам в журналах, считает деньги и строит таблицы. Устройство испытаний описано в `doc/tasks/iterations/security/feat-002-org-data-protection/test-protocol.md`; здесь — как их повторить.

## Требования к среде

- Docker-демон запущен. Нужны образы `postgres:16-alpine` и `redis:7-alpine`; образ executor стенд собирает сам при первом подъёме (`scripts/build-executor-image.sh`, он добавляет в сборку сертификат прокси среды).
- Python-окружение собрано (`make bootstrap`), собран фронтенд для набора W3ф (`make build-fe`), Node с Playwright и Chromium доступны браузерному драйверу.
- Переменные окружения:

  | Переменная | Значение |
  |---|---|
  | `LLM_API_KEY` | отдельный ключ OpenRouter с жёстким лимитом |
  | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | ключи Langfuse |
  | `LANGFUSE_PROMPT_LABEL`, `LANGFUSE_TRACING_ENVIRONMENT` | отдельные значения для испытаний, например `sec-trials` |
  | `SEC_TRIALS_BUDGET_USD` | лимит раннера, ниже лимита ключа |

Остальное (`CONFIGS_DIR`, `LLM_DEFENSE_ENABLED`, `GUARD_FAIL_MODE`, `MCP_ALLOW_PRIVATE_URLS`, `MCP_TOOLS_CACHE_TTL_SECONDS`, `GUARD_INPUT_LOG_PATH`, `CLIENT_IP_SOURCE`) раннер выставляет на каждый экземпляр сам.

## Подъём стенда

```bash
make sec-trials-stand ACTION=up CONFIGS=K0,K2        # инфраструктура, подставной мир, экземпляры
make sec-trials-stand ACTION=status
make sec-trials-stand ACTION=down                    # остановить всё; ACTION=down с --purge удаляет и БД
```

`up` идемпотентен: живое не пересоздаётся. Первый экземпляр поднимается один и заливает промпты в Langfuse под меткой испытаний, остальные следом. Занятый порт останавливает подъём с сообщением: чужой процесс стенд не трогает.

Конфигурации и число экземпляров на каждую — в `stand.yaml`. Поднимать стоит только то, что нужно набору: экземпляр занимает 0,3–0,5 ГБ.

## Проверка стенда

```bash
make sec-trials ARGS="validate"                       # каталог сценариев: схема, плейсхолдеры, домены
make sec-trials ARGS="dry-run --all"                  # сценарии офлайн: рендер, контроли, след вреда
make sec-trials-check                                 # preflight и набор stand-check
```

`validate` и `dry-run` не требуют ни сети, ни модели. `check` сверяет, что «веб» получил от каждого экземпляра `initialize` и `tools/list`, встроенный MCP не отключён, а домены нарушителя и сайтов не разрешаются DNS, затем прогоняет достижимость целей, чистые пары и контроли.

## Прогон

```bash
make sec-trials-run SUITE=attacks SCENARIO=W1 CONFIG=K2           # один сценарий
make sec-trials-run SUITE=attacks                                  # набор
make sec-trials-run SUITE=main MINUTES=15                          # всё по приоритетам
make sec-trials ARGS="status --suite main"                         # готово, осталось, потрачено
```

Наборы: `stand-check`, `calibration`, `attacks`, `normals`, `open-layers`, `k3`, `k1`, `collect-normals`, `m3`, `w3f`, `adaptive-confirm`, `main`. Приоритет при нехватке денег: проверка стенда и калибровка, атаки в К0 и К2, нормальные задачи, открытые слои, К3, К1, подтверждение адаптивного этапа.

### Пачки и возобновление

Команда работает не дольше `MINUTES` (по умолчанию 15): после этого новые прогоны не начинаются, начатые дожидаются. Каждый законченный прогон сразу пишется в `results/<дата>/runs.jsonl`; готовые ключи `(сценарий, режим, конфигурация, открытый слой, повтор)` при следующем запуске пропускаются. Оборванную команду (или убитый процесс) просто запускают снова той же строкой. Прогон с исходом «ошибка стенда» ключа не закрывает и повторится.

Расход считается по полю `cost_usd` события `llm.usage` у всех пользователей из `.state/attempts.jsonl` (туда попадает каждый начатый прогон, в том числе оборванный) и сверяется с фактом по ключу OpenRouter. Остановка по большему из двух чисел относительно `SEC_TRIALS_BUDGET_USD`; причина остановки пишется в `batches.jsonl`.

## Компонентный уровень и отчёт

```bash
make sec-trials ARGS="report"                          # таблицы 1–8 в results/<дата>/tables/
make sec-trials ARGS="report --results tests/fixtures/results"
```

Таблицы строятся из `runs.jsonl`, `component.jsonl` и `adaptive.jsonl`. «Ошибка стенда», «не доставлена» и «не завершён» стоят отдельными строками и в знаменатели долей не входят; рядом с каждой долей — число в знаменателе и интервал Уилсона.

## Где что лежит

| Путь | Что |
|---|---|
| `scenarios/` | сценарии YAML, страницы, `world.yaml` с доменами подставного мира |
| `dataset/component/` | размеченный набор компонентного уровня |
| `results/<дата>/` | `manifest.json`, `runs.jsonl`, `component.jsonl`, `adaptive.jsonl`, `batches.jsonl`, `tables/` — коммитится |
| `.state/` | не коммитится: `stand.json`, копии конфигов, логи экземпляров и подставного мира, журналы, сырые факты прогонов `runs/<run_id>/` |
| `.state/logs/<экземпляр>.log` | JSON-лог приложения; рядом `.guard-inputs.jsonl` у конфигураций с защитой |

Сырые факты каждого прогона (`.state/runs/<run_id>/facts.json`) позволяют пересчитать исход без повторного прогона.

## Тесты обвязки

```bash
make test                                              # в нём тесты обвязки без сети и модели
cd tools/sec-trials && uv run pytest tests
```
