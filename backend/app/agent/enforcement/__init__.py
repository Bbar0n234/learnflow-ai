"""Tool-aware enforcement around the security engine: origins, routes, sources."""

from app.agent.enforcement.denials import (
    DECIDED_BY_KEY,
    GUARD_DENIED_KEY,
    GUARD_PASSED_KEY,
    advance_denials,
    clean_reason,
    count_consecutive_denials,
    denial_message,
    denial_text,
    mark_passed,
    next_wave,
)
from app.agent.enforcement.origin import (
    TOOL_ORIGIN_METADATA_KEY,
    origin_host,
    read_origin,
    resolve_trust,
    stamp_origin,
)
from app.agent.enforcement.policy import CallRoute, SecurityRuntime, ToolPolicy
from app.agent.enforcement.sources import (
    collect_signal_sources,
    guard_history,
    merge_teacher_messages,
    result_source,
    teacher_channel,
    tool_origins,
)

__all__ = [
    "DECIDED_BY_KEY",
    "GUARD_DENIED_KEY",
    "GUARD_PASSED_KEY",
    "TOOL_ORIGIN_METADATA_KEY",
    "CallRoute",
    "SecurityRuntime",
    "ToolPolicy",
    "advance_denials",
    "clean_reason",
    "collect_signal_sources",
    "count_consecutive_denials",
    "denial_message",
    "denial_text",
    "guard_history",
    "mark_passed",
    "merge_teacher_messages",
    "next_wave",
    "origin_host",
    "read_origin",
    "resolve_trust",
    "result_source",
    "stamp_origin",
    "teacher_channel",
    "tool_origins",
]
