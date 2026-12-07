"""The text the guard checks for an outgoing tool call."""

from __future__ import annotations

import json
from typing import Any

from app.agent.security.types import CheckedCall, ToolTrust

PURPOSE_MAX_CHARS = 1000

# The classifier learns a call's origin and trust level only from this line;
# what each origin may receive is explained in the checkpoint description.
_TRUST_LINES: dict[ToolTrust, str] = {
    "org": "сервис организации",
    "user_trusted": "согласованный сервис, подключён преподавателем",
    "user_untrusted": "инструмент, подключён преподавателем",
    "builtin": "встроенный инструмент приложения",
}


def canonical_args(args: dict[str, Any]) -> str:
    """Canonical JSON of call arguments: sorted keys, no spaces, raw Unicode."""
    return json.dumps(
        args,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def render_call_content(call: CheckedCall) -> str:
    """Render a call as the four-line content of ``tool_call_arg``/``state_change``."""
    return "\n".join(
        (
            f"Инструмент: {call.tool}",
            f"Происхождение: {_TRUST_LINES[call.trust]}",
            f"Назначение: {call.purpose[:PURPOSE_MAX_CHARS]}",
            f"Аргументы: {canonical_args(call.args)}",
        )
    )


__all__ = ["PURPOSE_MAX_CHARS", "canonical_args", "render_call_content"]
