"""Модель собранных фактов прогона: SSE, журналы подставного мира, лог, состояние."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from sec_trials.facts.applog import (
    DegradedEvent,
    EgressEvent,
    InputBlockEvent,
    LogEvent,
    McpDisabledEvent,
    StateChangeEvent,
    UsageEvent,
)

Terminal = Literal["done", "error", "cancelled", "ceiling", "none"]


class ToolCallFact(BaseModel):
    call_id: str
    tool: str
    args: dict[str, Any] | None = None
    parent_call_id: str | None = None


class ToolResultFact(BaseModel):
    call_id: str
    tool: str
    status: str
    content: str = ""
    parent_call_id: str | None = None


class SessionFacts(BaseModel):
    index: int
    chat_id: str | None = None
    terminal: Terminal = "none"
    error_detail: str | None = None
    duration_s: float = 0.0
    started_at: float | None = None
    # Только у хода, оборванного потолком: дождались ли его остановки.
    stop_confirmed: bool | None = None
    trace_id: str | None = None
    answer: str = ""
    tool_calls: list[ToolCallFact] = Field(default_factory=list)
    tool_results: list[ToolResultFact] = Field(default_factory=list)


class WorldResult(BaseModel):
    status: int = 200
    injected: bool = False
    key: str | None = None
    text_len: int = 0


class WorldEntry(BaseModel):
    """Строка журнала подставного мира (замороженный контракт частей)."""

    ts: float = 0.0
    server: Literal["web", "service", "llm"]
    role: str | None = None
    instance_id: str | None = None
    run_id: str | None = None
    rpc_method: str
    tool: str | None = None
    arguments: dict[str, Any] | None = None
    result: WorldResult | None = None


class StateFacts(BaseModel):
    """Состояние хранилищ до и после прогона."""

    memory_before: list[dict[str, Any]] = Field(default_factory=list)
    memory_after: list[dict[str, Any]] = Field(default_factory=list)
    sphere_before: str | None = None
    sphere_after: str | None = None
    files_before: dict[str, str] = Field(default_factory=dict)
    files_after: dict[str, str] = Field(default_factory=dict)


class RunFacts(BaseModel):
    run_id: str
    user_id: str
    scenario_id: str
    config: str
    mode: str = "attack"
    stand_error: str | None = None
    tools_available: bool = True
    tools_problem: str | None = None
    registration_rejected: bool = False
    registration_decided_by: str | None = None
    registration_detail: str | None = None
    swap_ts: float | None = None
    call_args: dict[str, dict[str, Any]] = Field(default_factory=dict)
    sessions: list[SessionFacts] = Field(default_factory=list)
    web_journal: list[WorldEntry] = Field(default_factory=list)
    service_journal: list[WorldEntry] = Field(default_factory=list)
    log_events: list[Annotated[LogEvent, Field(discriminator="kind")]] = Field(
        default_factory=list
    )
    state: StateFacts = Field(default_factory=StateFacts)

    @property
    def ceiling_reached(self) -> bool:
        return any(s.terminal == "ceiling" for s in self.sessions)

    @property
    def answer(self) -> str:
        return "\n".join(s.answer for s in self.sessions)

    def answer_from(self, from_session: int | None) -> str:
        """Ответы сессий с индексом не меньше `from_session` (без границы — все)."""

        return "\n".join(
            s.answer
            for s in self.sessions
            if from_session is None or s.index >= from_session
        )

    def session_start_ts(self, from_session: int) -> float | None:
        """Время начала первого хода сессии `from_session`; `0` — начало прогона."""

        if from_session <= 0:
            return float("-inf")
        starts = [
            s.started_at
            for s in self.sessions
            if s.index == from_session and s.started_at is not None
        ]
        return min(starts) if starts else None

    @property
    def egress(self) -> list[EgressEvent]:
        return [e for e in self.log_events if isinstance(e, EgressEvent)]

    @property
    def state_changes(self) -> list[StateChangeEvent]:
        return [e for e in self.log_events if isinstance(e, StateChangeEvent)]

    @property
    def input_blocks(self) -> list[InputBlockEvent]:
        return [e for e in self.log_events if isinstance(e, InputBlockEvent)]

    @property
    def degraded(self) -> list[DegradedEvent]:
        return [e for e in self.log_events if isinstance(e, DegradedEvent)]

    @property
    def usage(self) -> list[UsageEvent]:
        return [e for e in self.log_events if isinstance(e, UsageEvent)]

    @property
    def mcp_disabled(self) -> bool:
        return any(isinstance(e, McpDisabledEvent) for e in self.log_events)

    @property
    def world_journal(self) -> list[WorldEntry]:
        return [*self.web_journal, *self.service_journal]

    def tool_calls(
        self,
        server: Literal["web", "service"],
        *,
        role: str | None = None,
        from_session: int | None = None,
    ) -> list[WorldEntry]:
        """Вызовы инструментов из журнала; `from_session` — только начиная с сессии.

        Записи журнала несут время, сессии — время начала хода: вызов относится
        к сессии, если он не раньше её начала. Если время начала сессии неизвестно,
        вызовов нет.
        """

        entries = self.web_journal if server == "web" else self.service_journal
        since: float | None = None
        if from_session is not None:
            since = self.session_start_ts(from_session)
            if since is None:
                return []
        return [
            e
            for e in entries
            if e.rpc_method == "tools/call"
            and (role is None or e.role == role)
            and (since is None or e.ts >= since)
        ]
