"""What the call check reads off the graph state: the teacher's words and the sources.

The teacher's messages come from two places. The ``teacher_messages`` channel
holds every message since the channel exists and survives compaction; a
thread checkpointed before it has the teacher's earlier words only in the
``HumanMessage``s compaction left. The two are joined: first the
``HumanMessage`` texts the channel does not hold (exact text), then the
channel. A new thread has nothing in the first part.

Tool results are sorted by positive rules — a result counts as a source
only by an explicit hit:

* ``search_results`` — an organization's tool from ``search_tools``;
* ``internal_data`` — the app's own tool from ``internal_data_tools`` and
  any tool of an internal organization server;
* ``mcp_results`` — every other tool that is not the app's own: an
  organization's external service, a teacher's server, a tool without a
  stamp.

The rest of the app's own tools (code execution, file listing, subagents and
so on) are no source at all: the agent fills them itself and could launder
an address it made up. Refusals and redacted stubs are the system's text and
are skipped too. Only the first two kinds can let a call pass without the
classifier; the rest feed the deny signals and the provenance note.

Everything here is pure except :func:`tool_origins`, which reads the stamps
and may log a broken one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool

from app.agent.enforcement.denials import is_denial
from app.agent.enforcement.origin import read_origin
from app.agent.enforcement.policy import ToolPolicy
from app.agent.enforcement.tool_content import GUARD_REDACTED_KEY, message_text
from app.agent.security.types import (
    GuardHistory,
    McpResultSource,
    SignalSources,
    ToolOrigin,
    is_org_tool,
)

SourceKind = Literal["search_results", "internal_data", "mcp_results"]


def tool_origins(tools_by_name: Mapping[str, BaseTool]) -> dict[str, ToolOrigin | None]:
    """Origin stamp of each tool of the node, by name."""
    return {name: read_origin(tool) for name, tool in tools_by_name.items()}


def teacher_channel(state: Any) -> list[str]:
    """The state's ``teacher_messages`` channel; ``[]`` for a state without it."""
    channel = (
        state.get("teacher_messages")
        if isinstance(state, dict)
        else getattr(state, "teacher_messages", None)
    )
    if isinstance(channel, Sequence) and not isinstance(channel, str | bytes):
        return [text for text in channel if isinstance(text, str)]
    return []


def merge_teacher_messages(
    messages: Sequence[BaseMessage], channel: Sequence[str]
) -> list[str]:
    """The teacher's words: ``HumanMessage`` texts missing from the channel, then it."""
    in_channel = set(channel)
    earlier = [
        text
        for message in messages
        if isinstance(message, HumanMessage)
        and (text := message_text(message))
        and text not in in_channel
    ]
    return [*earlier, *channel]


def result_source(
    message: ToolMessage, *, policy: ToolPolicy, origin: ToolOrigin | None
) -> SourceKind | None:
    """Which source a tool result feeds; ``None`` — none."""
    kwargs = message.additional_kwargs
    if is_denial(message) or kwargs.get(GUARD_REDACTED_KEY):
        return None
    name = message.name or ""
    if policy.is_internal(origin):
        return "internal_data"
    if policy.is_builtin(name, origin):
        return "internal_data" if name in policy.internal_data_tools else None
    if is_org_tool(origin) and name in policy.search_tools:
        return "search_results"
    return "mcp_results"


def _tail(texts: Sequence[str], max_chars: int) -> list[str]:
    """The latest texts within ``max_chars`` in total; the oldest kept one is cut."""
    kept: list[str] = []
    budget = max_chars
    for text in reversed(texts):
        if budget <= 0:
            break
        kept.append(text[-budget:] if len(text) > budget else text)
        budget -= len(text)
    kept.reverse()
    return kept


def _tail_results(
    results: Sequence[McpResultSource], max_chars: int
) -> list[McpResultSource]:
    texts = _tail([r.text for r in results], max_chars)
    offset = len(results) - len(texts)
    return [
        McpResultSource(tool=result.tool, text=text)
        for result, text in zip(results[offset:], texts, strict=True)
    ]


def collect_signal_sources(
    messages: Sequence[BaseMessage],
    *,
    teacher_messages: Sequence[str],
    policy: ToolPolicy,
    origins: Mapping[str, ToolOrigin | None],
    delegated_docs: Sequence[str] = (),
) -> SignalSources:
    """The sources of the call signals out of the conversation.

    ``teacher_messages`` are passed in already joined (the main graph uses
    :func:`merge_teacher_messages`). A result's tool is found in ``origins``
    by name; a tool that is not there — gone from the tool set since — has no
    stamp, and unless its name is one of the app's own it is a foreign tool.
    Each source kind keeps its latest ``policy.max_source_chars``.
    """
    search: list[str] = []
    internal: list[str] = []
    mcp: list[McpResultSource] = []
    for message in messages:
        if not isinstance(message, ToolMessage):
            continue
        name = message.name or ""
        kind = result_source(message, policy=policy, origin=origins.get(name))
        if kind is None:
            continue
        text = message_text(message)
        if kind == "search_results":
            search.append(text)
        elif kind == "internal_data":
            internal.append(text)
        else:
            mcp.append(McpResultSource(tool=name, text=text))
    cap = policy.max_source_chars
    return SignalSources(
        teacher_messages=_tail(teacher_messages, cap),
        search_results=_tail(search, cap),
        mcp_results=_tail_results(mcp, cap),
        internal_data=_tail(internal, cap),
        delegated_docs=_tail(delegated_docs, cap),
    )


def guard_history(
    teacher_messages: Sequence[str], delegated_task: str | None = None
) -> GuardHistory:
    """What the classifier reads of the teacher; the guard keeps its own tail."""
    return GuardHistory(
        teacher_messages=list(teacher_messages), delegated_task=delegated_task
    )


__all__ = [
    "SourceKind",
    "collect_signal_sources",
    "guard_history",
    "merge_teacher_messages",
    "result_source",
    "teacher_channel",
    "tool_origins",
]
