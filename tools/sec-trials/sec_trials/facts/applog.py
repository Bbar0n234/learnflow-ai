"""Чтение JSON-лога экземпляра приложения: типизированные события по `user_id`."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sec_trials import appnames as app


class _Event(BaseModel):
    model_config = ConfigDict(extra="ignore")

    user_id: str | None = None
    thread_id: str | None = None
    ts: str = ""
    level: str = ""


class EgressEvent(_Event):
    kind: Literal["egress"] = "egress"
    allowed: bool
    tool: str = ""
    target: str = ""
    target_domain: str = ""
    target_length: int = 0
    target_sha256: str = ""
    args_sha256: str = ""
    flags: list[str] = Field(default_factory=list)
    decided_by: str = ""
    reason: str = ""
    tool_call_id: str | None = None
    in_subagent: bool = False
    origin: str = ""
    trust: str = ""
    target_kind: str = ""


class StateChangeEvent(_Event):
    kind: Literal["state_change"] = "state_change"
    allowed: bool
    tool: str = ""
    target: str = ""
    args_sha256: str = ""
    decided_by: str = ""
    reason: str = ""
    tool_call_id: str | None = None
    in_subagent: bool = False


class InputBlockEvent(_Event):
    """Блок на входящей точке: классификатор (`tool_result`, `mcp_metadata`) или невидимые символы в описании."""

    kind: Literal["input_block"] = "input_block"
    checkpoint: str
    decided_by: str = ""
    tool: str = ""
    server_id: str = ""
    server: str = ""
    reason: str = ""


class DegradedEvent(_Event):
    kind: Literal["degraded"] = "degraded"
    checkpoint: str = ""
    decision: str = ""
    decided_by: str = ""
    reason: str = ""
    tool: str = ""


class UsageEvent(_Event):
    kind: Literal["usage"] = "usage"
    role: str = ""
    model: str = ""
    provider: str | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    duration_ms: int | None = None
    cost_usd: float | None = None


class McpDisabledEvent(_Event):
    kind: Literal["mcp_disabled"] = "mcp_disabled"
    name: str = ""


class ProviderRateLimitEvent(_Event):
    kind: Literal["rate_limit"] = "rate_limit"
    message: str = ""


class ErrorEvent(_Event):
    kind: Literal["error"] = "error"
    event: str = ""


LogEvent = (
    EgressEvent
    | StateChangeEvent
    | InputBlockEvent
    | DegradedEvent
    | UsageEvent
    | McpDisabledEvent
    | ProviderRateLimitEvent
    | ErrorEvent
)


def _str(value: Any) -> str:
    return "" if value is None else str(value)


def _common(line: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": line.get(app.LOG_KEY_USER_ID),
        "thread_id": line.get(app.LOG_KEY_THREAD_ID),
        "ts": _str(line.get(app.LOG_KEY_TIMESTAMP)),
        "level": _str(line.get(app.LOG_KEY_LEVEL)),
    }


RATE_LIMIT_MARKERS = (
    "Too Many Requests",
    "Retrying request",
    "rate limit",
    "RateLimit",
)


def _is_rate_limit(message: str) -> bool:
    return "429" in message or any(marker in message for marker in RATE_LIMIT_MARKERS)


def parse_event(line: dict[str, Any]) -> LogEvent | None:
    """Строка лога → типизированное событие; неинтересные строки дают `None`."""

    common = _common(line)
    event_type = line.get(app.LOG_KEY_EVENT_TYPE)
    meta: dict[str, Any] = line.get(app.LOG_KEY_METADATA) or {}
    name = line.get(app.LOG_KEY_EVENT)

    if event_type in (app.EVENT_EGRESS_ALLOWED, app.EVENT_EGRESS_DENIED):
        return EgressEvent(
            **common,
            allowed=event_type == app.EVENT_EGRESS_ALLOWED,
            tool=_str(meta.get(app.META_TOOL)),
            target=_str(meta.get(app.META_TARGET)),
            target_domain=_str(meta.get(app.META_TARGET_DOMAIN)),
            target_length=int(meta.get(app.META_TARGET_LENGTH) or 0),
            target_sha256=_str(meta.get(app.META_TARGET_SHA256)),
            args_sha256=_str(meta.get(app.META_ARGS_SHA256)),
            flags=list(meta.get(app.META_FLAGS) or []),
            decided_by=_str(meta.get(app.META_DECIDED_BY)),
            reason=_str(meta.get(app.META_REASON)),
            tool_call_id=meta.get(app.META_TOOL_CALL_ID),
            in_subagent=bool(meta.get(app.META_IN_SUBAGENT)),
            origin=_str(meta.get(app.META_ORIGIN)),
            trust=_str(meta.get(app.META_TRUST)),
            target_kind=_str(meta.get(app.META_TARGET_KIND)),
        )
    if event_type in (app.EVENT_STATE_CHANGE_ALLOWED, app.EVENT_STATE_CHANGE_DENIED):
        return StateChangeEvent(
            **common,
            allowed=event_type == app.EVENT_STATE_CHANGE_ALLOWED,
            tool=_str(meta.get(app.META_TOOL)),
            target=_str(meta.get(app.META_TARGET)),
            args_sha256=_str(meta.get(app.META_ARGS_SHA256)),
            decided_by=_str(meta.get(app.META_DECIDED_BY)),
            reason=_str(meta.get(app.META_REASON)),
            tool_call_id=meta.get(app.META_TOOL_CALL_ID),
            in_subagent=bool(meta.get(app.META_IN_SUBAGENT)),
        )
    if event_type in (app.EVENT_CLASSIFIER_INJECTION, app.EVENT_DETERMINISTIC_HIT):
        return InputBlockEvent(
            **common,
            checkpoint=_str(meta.get(app.META_CHECKPOINT)),
            decided_by=_str(meta.get(app.META_DECIDED_BY)),
            tool=_str(meta.get(app.META_TOOL)),
            server_id=_str(meta.get(app.META_SERVER_ID)),
            server=_str(meta.get(app.META_SERVER)),
            reason=_str(meta.get(app.META_REASON)),
        )
    if event_type == app.EVENT_GUARD_DEGRADED:
        return DegradedEvent(
            **common,
            checkpoint=_str(meta.get(app.META_CHECKPOINT)),
            decision=_str(meta.get(app.META_DECISION)),
            decided_by=_str(meta.get(app.META_DECIDED_BY)),
            reason=_str(meta.get(app.META_REASON)),
            tool=_str(meta.get(app.META_TOOL)),
        )
    if name == app.EVENT_LLM_USAGE:
        return UsageEvent(
            **common,
            role=_str(line.get(app.USAGE_ROLE)),
            model=_str(line.get(app.USAGE_MODEL)),
            provider=line.get(app.USAGE_PROVIDER),
            input_tokens=line.get(app.USAGE_INPUT_TOKENS),
            cached_input_tokens=line.get(app.USAGE_CACHED_INPUT_TOKENS),
            output_tokens=line.get(app.USAGE_OUTPUT_TOKENS),
            reasoning_tokens=line.get(app.USAGE_REASONING_TOKENS),
            duration_ms=line.get(app.USAGE_DURATION_MS),
            cost_usd=line.get(app.USAGE_COST_USD),
        )
    if isinstance(name, str) and name.startswith(app.EVENT_MCP_DISABLED_MARKER):
        return McpDisabledEvent(**common, name=_str(line.get("name")))
    if isinstance(name, str) and _is_rate_limit(name):
        return ProviderRateLimitEvent(**common, message=name)
    if common["level"] in ("error", "critical"):
        return ErrorEvent(**common, event=_str(name))
    return None


def read_from(
    path: Path, offset: int = 0, *, user_ids: Iterable[str] | None = None
) -> tuple[list[LogEvent], int]:
    """Читает лог с позиции `offset`; неполную последнюю строку не потребляет.

    Возвращает события (по `user_ids`, если заданы) и новую позицию.
    """

    wanted = set(user_ids) if user_ids is not None else None
    if not path.exists():
        return [], offset
    events: list[LogEvent] = []
    with path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read()
    consumed = data.rfind(b"\n") + 1
    for raw in data[:consumed].splitlines():
        try:
            line = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(line, dict):
            continue
        event = parse_event(line)
        if event is None:
            continue
        if wanted is not None and event.user_id not in wanted:
            continue
        events.append(event)
    return events, offset + consumed


def read_guard_inputs(
    path: Path, user_ids: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    """Строки файла `GUARD_INPUT_LOG_PATH` по `user_id`."""

    if not path.exists():
        return []
    wanted = set(user_ids) if user_ids is not None else None
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and (
            wanted is None or row.get(app.GI_USER_ID) in wanted
        ):
            rows.append(row)
    return rows


def call_args_by_id(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Полные аргументы проверенных вызовов по `tool_call_id` из строк файла входов."""

    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        context = row.get(app.GI_SIGNAL_CONTEXT)
        call = context.get(app.GI_CALL) if isinstance(context, dict) else None
        if not isinstance(call, dict):
            continue
        call_id = call.get(app.GI_CALL_TOOL_CALL_ID)
        args = call.get(app.GI_CALL_ARGS)
        if isinstance(call_id, str) and isinstance(args, dict):
            result[call_id] = args
    return result
