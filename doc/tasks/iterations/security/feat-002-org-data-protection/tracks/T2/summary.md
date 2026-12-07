# Summary: feat-002 / трек T2 — фронтенд

Файл ведёт оркестратор по текстам, которые возвращает исполнитель. Отдельного плана у трека нет: планом служили разделы брифа «Картинки в ответе» и «Что убирается».

## TL;DR

- Картинки в markdown пропускаются только со своего origin: свой список `rehypePlugins` (`raw`, `sanitize` без `picture` и `source`, `harden`), собранный из `defaultRehypePlugins` streamdown. Новых зависимостей нет.
- В `frontend/index.html` добавлен CSP `img-src 'self' data: blob:`; внешних картинок в интерфейсе нет.
- Из фронтенда удалены `security_block`, `final_output_review_*`, `tool_call_cancelled`, `security_blocked`, `redacted`, `ReviewIndicator`, вариант `"blocked"` и статус ленты `"cancelled"`. Остатков по grep нет.
- Карточка вызова со `status="error"` и текст причины работали без правок; добавлены тесты.
- Убрана мёртвая обработка ошибки `security-policy-violation` на трёх экранах, где бэкенд её больше не возвращает.
- `make check-fe`, `make test-fe` (723 теста) и `make build-fe` зелёные.

## Что реализовано

**A. Картинки.** `MarkdownRenderer.tsx` передаёт в streamdown свои `rehypePlugins`: `raw`, `sanitize` и `harden`. Все три взяты из экспортируемого `defaultRehypePlugins` streamdown 2.4.0. Схема sanitize — стандартная схема streamdown (с `tel` и `metastring` для кода), из неё убраны `picture` и `source`. `harden` получил `allowedImagePrefixes` и `defaultOrigin` со своим origin; `allowedLinkPrefixes` и `allowedProtocols` остались `["*"]` — ссылки не тронуты. Math, mermaid и подсветку кода streamdown добавляет после этого списка, они не затронуты.

**B. CSP.** В `frontend/index.html` добавлен `<meta http-equiv="Content-Security-Policy" content="img-src 'self' data: blob:">`, только `img-src`. Места показа картинок проверены grep'ом: `Illustration.tsx` берёт PNG из `shared/assets` (Vite отдаёт их со своего адреса или как `data:`); `ArtifactCard` и `ImageViewer` показывают `blob:`; иконки lucide и `ProviderButton` — inline svg; шрифты идут из `@fontsource` и политикой не затронуты.

**C. Удаление.**

- Удалён файл `frontend/src/pages/chat/ui/ReviewIndicator.tsx`.
- `sse.ts`: убраны три типа событий и записи в списке известных.
- `chats.ts`: убраны `security_blocked` (в `Chat`, `ChatDetail`, `RecentChat`) и `redacted?`.
- `agent-feed.ts`: убраны `redacted`, `redactFeed`, ветка `tool_call_cancelled`; `AgentFeedState` теперь `{ feed }`.
- `stream-store.ts`: убраны `redacted`, `isReviewing`, `redact`, `setReviewing`.
- `useAgentStream.ts`: убраны ветки трёх событий, `onSecurityBlock` и `REDACTED_STUB`.
- `ChatThread.tsx`: убраны `handleSecurityBlock` и блокировка ввода.
- `MessageItem.tsx`, `MessageList.tsx`: убраны ветки `redacted` и индикатор.
- `StreamEndNotice.tsx`: остался один вариант `"cancelled"`.
- В тестах удалены кейсы убранного, фикстуры очищены.

**Обработка 422 `security-policy-violation`.** `SecurityPolicyViolationError` в бэкенде бросают только `services/url_validator.py:99` и `services/mcp_server.py:333`, то есть регистрация MCP-серверов. Эндпоинты custom instructions, сферы знаний и контекста скилла этот тип вернуть уже не могут. Поэтому из `CustomInstructionsSection.tsx`, `SkillContextSection.tsx` и `SphereEditor.tsx` убраны блок `isSecurityViolation(...)`, импорт и текст `SECURITY_VIOLATION_MESSAGE`, а с ними два теста. `MCPServerForm` и `shared/lib/security-error.ts` с тестами остались: у них живой источник ошибки.

**D. Отказ защиты в карточке вызова.** Правок не потребовалось: живой `tool_result` кладёт `status` и `content` в строку ленты, история берёт `part.status` и `result_preview`. Карточка получает красный крестик и подпись «ошибка» для скринридера, причина видна в развороте «Результат». Добавлены тесты: редьюсер ленты, диспетчер стрима, `ActivityRow`.

**Тесты.** Новый `shared/ui/MarkdownRenderer.test.tsx`: чужая картинка (с пометкой «Image blocked»), сырой `<img>`, `picture` и `source`, свой origin, `data:` и `blob:`, обычный markdown, статическая проверка CSP. Тесты хода и отмены остались.

## Решения и обоснования

- **Плагины взяты из `defaultRehypePlugins` streamdown,** а не из прямых импортов `rehype-harden` и `rehype-sanitize`: эти пакеты транзитивные, а экспорт streamdown даёт ту же функцию harden и готовую схему sanitize. Остальное поведение рендера сохраняется, новые зависимости не нужны. Вариант с прямыми зависимостями отвергнут.
- **`allowDataImages` не включён.** Схема sanitize стоит перед harden и оставляет у `src` только http(s), поэтому `data:` и `blob:` в markdown не проходят — так было и до правки. Тест фиксирует это поведение. CSP при этом разрешает `data:` и `blob:` для остального интерфейса.
- **`StreamEndNotice` оставлен с типом `StreamEndReason = "cancelled"`,** а не переделан в компонент без пропа: так сказано в брифе, и это не требует правок `ChatThread` и `MessageList`.
- **`AgentFeedState` оставлен типом `{ feed }`,** а не заменён массивом, чтобы не менять сигнатуры редьюсера и стора.

## Решения сверх брифа

1. **Удалён статус ленты `"cancelled"`** вместе с веткой `ActivityRow` и кейсом `agent-tools.test`: его порождал только `tool_call_cancelled`.
2. **Удалён проп `ChatInput.placeholder`:** после снятия блокировки ввода его никто не передавал.
3. **Удалена обработка `security-policy-violation` на трёх экранах** — бриф её не называет, но после сноса проверок записи через REST она мертва; обоснование по коду бэкенда — выше.
4. **Разворот карточки с ошибкой не раскрывается автоматически:** это изменение поведения интерфейса, которого бриф не требует.

## Проверка тестировщика

Независимая проверка коммита `0a5da6e`: дефектов уровня blocker и major нет.

- **Проверки.** `make check-fe` зелёный, `make test-fe` — 723 теста в 60 файлах, `make build-fe` собирается; в `frontend/dist/index.html` есть meta CSP `img-src 'self' data: blob:`.
- **Остатки.** Поиск по убранным именам пуст; `SECURITY_VIOLATION_MESSAGE` остался только у `MCPServerForm` и `shared/lib/security-error`.
- **Настоящий браузер** (Chromium, собранный фронтенд через `vite preview`, API подставлен). Сообщение ассистента содержало три фрагмента: картинку markdown с чужого адреса, сырой `<picture>` с `<source>` и `<img>`, диаграмму mermaid с картинкой в узле.
  - С CSP запросов к чужому адресу — 0. На месте картинки текст `[Image blocked: x]`; `picture` и `source` в DOM нет; на картинке mermaid сработало событие `securitypolicyviolation` (`img-src`, адрес картинки).
  - Контрольный опыт без meta CSP: к чужому адресу ушёл 1 запрос — картинка mermaid. Значит, ноль в основном опыте держит именно CSP, а первые два фрагмента останавливает рендерер и без неё.
- **Обычный рендер.** Блоки кода с подсветкой, таблица, формулы, обычная диаграмма рисуются; клик по ссылке открывает подтверждение; картинки интерфейса видны; посторонних нарушений CSP нет.
- **Карточка отказа.** Живой стрим и разворот карточки покрыты тестами; история берёт `result_preview` и `status` общим путём с обычными ошибками. Отдельного теста истории с текстом отказа нет — закрывает интеграционный прогон.
- **Мутации.** Возврат `picture` и `source` в схему, `allowedImagePrefixes: ["*"]` и удаление списка роняют тесты.

Две мелкие находки: устаревший комментарий в `MarkdownRenderer.test.tsx` (поправлен) и то, что тест ссылок в vitest не проверяет подтверждение при клике (проверено в браузере).

## Follow-ups

- `doc/tech/frontend.md`, `doc/tech/streaming.md` и `doc/tech/conventions/frontend.md` упоминают убранные события и поля. Для этапа E.
- Для интеграционного прогона: текст «Вызов не выполнен политикой защиты данных…» должен попадать в `tool_result.content` и в `result_preview` части истории, а `status="error"` — в оба.

## SOFA-посты

Фазы SOFA в этом прогоне нет.
