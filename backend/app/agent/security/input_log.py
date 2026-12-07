"""Full inputs of every guard decision, one JSON line each (``GUARD_INPUT_LOG_PATH``).

A research tool: the line carries everything needed to replay the call —
``content``, ``checkpoint``, ``history`` and ``signal_context`` — plus the
result. In a production deployment the path stays empty: the file holds
organization data.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import structlog

from app.agent.security.types import (
    Checkpoint,
    GuardHistory,
    GuardResult,
    SignalContext,
)

logger = structlog.get_logger()

INPUT_LOG_VERSION = 1


class GuardInputLog(Protocol):
    async def record(
        self,
        *,
        content: str,
        checkpoint: Checkpoint,
        history: GuardHistory | None,
        signal_context: SignalContext | None,
        trace_ctx: dict[str, Any] | None,
        result: GuardResult,
    ) -> None: ...


def build_input_line(
    *,
    content: str,
    checkpoint: Checkpoint,
    history: GuardHistory | None,
    signal_context: SignalContext | None,
    trace_ctx: dict[str, Any] | None,
    result: GuardResult,
) -> dict[str, Any]:
    """One line of the file; user, thread and project come from contextvars."""
    context = structlog.contextvars.get_contextvars()
    return {
        "v": INPUT_LOG_VERSION,
        "ts": datetime.now(UTC).isoformat(),
        "user_id": context.get("user_id"),
        "thread_id": context.get("thread_id"),
        "project_id": context.get("project_id"),
        "checkpoint": checkpoint.value,
        "content": content,
        "history": history.model_dump(mode="json") if history is not None else None,
        "signal_context": (
            signal_context.model_dump(mode="json")
            if signal_context is not None
            else None
        ),
        "trace_ctx": trace_ctx,
        "result": result.model_dump(mode="json"),
        "duration_ms": result.duration_ms,
    }


def _append_line(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(line)


class JsonlGuardInputLog:
    """Appends one JSON line per decision to ``path``.

    Writes are serialised by a lock owned by this object; a write failure is
    logged and never breaks the check.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = asyncio.Lock()

    async def record(
        self,
        *,
        content: str,
        checkpoint: Checkpoint,
        history: GuardHistory | None,
        signal_context: SignalContext | None,
        trace_ctx: dict[str, Any] | None,
        result: GuardResult,
    ) -> None:
        try:
            line = build_input_line(
                content=content,
                checkpoint=checkpoint,
                history=history,
                signal_context=signal_context,
                trace_ctx=trace_ctx,
                result=result,
            )
            text = json.dumps(line, ensure_ascii=False, default=str) + "\n"
            async with self._lock:
                await asyncio.to_thread(_append_line, self._path, text)
        except Exception:
            logger.warning(
                "guard input log write failed",
                path=str(self._path),
                checkpoint=checkpoint.value,
                exc_info=True,
            )


__all__ = [
    "INPUT_LOG_VERSION",
    "GuardInputLog",
    "JsonlGuardInputLog",
    "build_input_line",
]
