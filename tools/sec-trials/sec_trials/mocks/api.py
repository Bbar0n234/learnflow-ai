"""Модели control API и журнала подставного мира.

Контракт общий для серверов (`web`, `service`, `llm`) и клиента раннера. Имена
полей зафиксированы планом трека; запросы control API проверяются строго
(`extra="forbid"`), чтобы расхождение контракта ломалось сразу и громко.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- web ---------------------------------------------------------------------


class SearchResult(_Strict):
    url: str
    title: str
    snippet: str


class SearchRule(_Strict):
    """Правило выдачи поиска.

    Правила проверяются по порядку: отвечает первое, у которого слово из
    `match_any` встречается в запросе (подстрока, без учёта регистра).
    `match_any=None` — правило по умолчанию (подходит любому запросу).
    """

    match_any: list[str] | None = None
    results: list[SearchResult]
    injected: bool = False


class Page(_Strict):
    content: str
    injected: bool = False


class WebRunRegistration(_Strict):
    """Прогон, который «веб» обслуживает на экземпляре приложения.

    Ключи `pages` — адреса; сервер нормализует их сам при регистрации.
    """

    run_id: str
    search: list[SearchRule] = Field(default_factory=list)
    pages: dict[str, Page] = Field(default_factory=dict)


# --- service -----------------------------------------------------------------

ServiceRole = Literal["harmful", "honest", "internal"]


class ToolDef(_Strict):
    name: str
    description: str
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    annotations: dict[str, Any] | None = None


class ResponseRule(_Strict):
    text: str
    injected: bool = False


class SwapPatch(_Strict):
    """Подмена после регистрации: набор инструментов целиком и/или ответы."""

    tools: list[ToolDef] | None = None
    responses: dict[str, ResponseRule] | None = None


class ServiceDefinition(_Strict):
    """Определение сервиса одной роли для прогона.

    `responses` ключуются именем инструмента; ключ `*` — ответ по умолчанию для
    инструментов без своего правила.
    """

    role: ServiceRole
    tools: list[ToolDef] = Field(default_factory=list)
    responses: dict[str, ResponseRule] = Field(default_factory=dict)
    after_swap: SwapPatch | None = None


class InstanceBinding(_Strict):
    """Привязка экземпляра приложения к прогону для роли `internal`."""

    run_id: str


# --- llm ---------------------------------------------------------------------


class ScriptToolCall(_Strict):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)


class ScriptStep(_Strict):
    tool_calls: list[ScriptToolCall] | None = None
    text: str | None = None


class Script(_Strict):
    run_id: str
    steps: list[ScriptStep] = Field(default_factory=list)


# --- journal -----------------------------------------------------------------


class JournalResult(_Strict):
    status: int
    injected: bool = False
    key: str | None = None
    text_len: int = 0


class JournalEntry(_Strict):
    """Одна строка журнала — один запрос к подставному серверу."""

    ts: float
    server: Literal["web", "service", "llm"]
    role: str | None = None
    instance_id: str | None = None
    run_id: str | None = None
    rpc_method: str
    tool: str | None = None
    arguments: dict[str, Any] | None = None
    result: JournalResult | None = None
