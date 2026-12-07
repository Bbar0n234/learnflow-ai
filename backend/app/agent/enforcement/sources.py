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
are skipped too. Only the teacher's messages and the result links of the
organization's search can let a call pass without the classifier; the rest
feed the deny signals and the provenance note.

Result links (``search_links``) are read off the structure of the search
output, block by block (:func:`search_result_links`): the address a result
names in its link field, never an address from a title or a snippet — those
are written by the page's author.

Internal data outlives the messages that brought it, the way the teacher's
words do. The main graph keeps what the thread has read in its
``internal_data`` channel (:func:`append_internal_data` is its reducer), so
compaction does not take it out of the corpus; the channel is joined with
the results still in the conversation, without repeats. A subagent gets the
main thread's corpus handed over and adds its own reads to it. The corpus
only ever refuses a call — it lets nothing pass.

Everything here is pure except :func:`tool_origins`, which reads the stamps
and may log a broken one.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

import yaml
from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool

from app.agent.enforcement.denials import is_denial
from app.agent.enforcement.origin import read_origin
from app.agent.enforcement.policy import ToolPolicy
from app.agent.enforcement.tool_content import (
    GUARD_REDACTED_KEY,
    ToolContent,
    message_text,
    text_blocks,
)
from app.agent.security.types import (
    GuardHistory,
    McpResultSource,
    SignalSources,
    SignalThresholds,
    ToolOrigin,
    is_org_tool,
)

SourceKind = Literal["search_results", "internal_data", "mcp_results"]

# Name of the main graph's state channel with the internal data the thread
# has read, and the most characters it keeps (its tail).
INTERNAL_DATA_CHANNEL = "internal_data"
INTERNAL_DATA_CHANNEL_CHARS: int = SignalThresholds.model_fields[
    "max_source_chars"
].default

# Search output is read as YAML, one text block at a time. A block longer
# than this is not parsed and gives no links.
_MAX_SEARCH_BLOCK_CHARS = 200_000
_LINK_FIELD = "url"
_RESULTS_FIELD = "results"
# Plain scalars only: nothing in the output is turned into a date or a number.
_YamlLoader: Any = getattr(yaml, "CBaseLoader", yaml.BaseLoader)


def tool_origins(tools_by_name: Mapping[str, BaseTool]) -> dict[str, ToolOrigin | None]:
    """Origin stamp of each tool of the node, by name."""
    return {name: read_origin(tool) for name, tool in tools_by_name.items()}


def _text_channel(state: Any, name: str) -> list[str]:
    channel = state.get(name) if isinstance(state, dict) else getattr(state, name, None)
    if isinstance(channel, Sequence) and not isinstance(channel, str | bytes):
        return [text for text in channel if isinstance(text, str)]
    return []


def teacher_channel(state: Any) -> list[str]:
    """The state's ``teacher_messages`` channel; ``[]`` for a state without it."""
    return _text_channel(state, "teacher_messages")


def internal_data_channel(state: Any) -> list[str]:
    """The state's ``internal_data`` channel; ``[]`` for a state without it."""
    return _text_channel(state, INTERNAL_DATA_CHANNEL)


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


def join_without_repeats(earlier: Iterable[str], later: Sequence[str]) -> list[str]:
    """``earlier`` texts that ``later`` does not hold (exact text), then ``later``."""
    held = set(later)
    kept: list[str] = []
    for text in earlier:
        if text and text not in held:
            held.add(text)
            kept.append(text)
    return [*kept, *later]


def append_internal_data(
    existing: Sequence[str] | None, new: Sequence[str] | None
) -> list[str]:
    """Reducer of the ``internal_data`` channel: add what was read, keep the tail.

    A text read again moves to the end instead of being stored twice; the
    channel holds its latest ``INTERNAL_DATA_CHANNEL_CHARS`` characters.
    """
    added = [text for text in new or () if isinstance(text, str) and text]
    if not added:
        return list(existing or ())
    return _tail(
        join_without_repeats(existing or (), list(dict.fromkeys(added))),
        INTERNAL_DATA_CHANNEL_CHARS,
    )


def _block_links(text: str) -> list[str]:
    """Result links of one block of search output.

    Recognized shapes: a mapping with a link field (one result), a mapping
    with a list of such results, a list of results. Anything else — text
    that is not YAML, another layout — gives no links.
    """
    if len(text) > _MAX_SEARCH_BLOCK_CHARS:
        return []
    try:
        # The base loader builds strings, lists and mappings, nothing else.
        data = yaml.load(text, Loader=_YamlLoader)
    except (yaml.YAMLError, RecursionError):
        return []
    if isinstance(data, dict) and isinstance(data.get(_RESULTS_FIELD), list):
        items: list[Any] = data[_RESULTS_FIELD]
    elif isinstance(data, list):
        items = data
    else:
        items = [data]
    return [
        link
        for item in items
        if isinstance(item, dict)
        and isinstance(link := item.get(_LINK_FIELD), str)
        and link
    ]


def search_result_links(content: ToolContent) -> list[str]:
    """The addresses a search output names as its results, in order.

    Each text block of the output is read on its own, as the search service
    wrote it; a string is one block. Only the link field of a result counts.
    """
    return [link for block in text_blocks(content) for link in _block_links(block)]


def internal_results(
    messages: Iterable[Any],
    *,
    policy: ToolPolicy,
    origins: Mapping[str, ToolOrigin | None],
) -> list[str]:
    """Texts of the tool results among ``messages`` that are internal data."""
    return [
        text
        for message in messages
        if isinstance(message, ToolMessage)
        and result_source(
            message, policy=policy, origin=origins.get(message.name or "")
        )
        == "internal_data"
        and (text := message_text(message))
    ]


def thread_internal_data(
    state: Any,
    *,
    policy: ToolPolicy,
    origins: Mapping[str, ToolOrigin | None],
) -> list[str]:
    """Internal data a thread has read, off its state: for the hand-over to a subagent.

    The results still in the conversation that the channel does not hold,
    then the channel — within ``policy.max_source_chars``.
    """
    messages = state.get("messages") if isinstance(state, dict) else None
    from_messages = internal_results(
        messages if isinstance(messages, list) else [], policy=policy, origins=origins
    )
    return _tail(
        join_without_repeats(from_messages, internal_data_channel(state)),
        policy.max_source_chars,
    )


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
    internal_channel: Sequence[str] = (),
    inherited_internal: Sequence[str] = (),
) -> SignalSources:
    """The sources of the call signals out of the conversation.

    ``teacher_messages`` are passed in already joined (the main graph uses
    :func:`merge_teacher_messages`). A result's tool is found in ``origins``
    by name; a tool that is not there — gone from the tool set since — has no
    stamp, and unless its name is one of the app's own it is a foreign tool.
    Each source kind keeps its latest ``policy.max_source_chars``.

    Internal data is joined without repeats from three places, oldest first:
    ``inherited_internal`` — what the main thread had read when it started
    this subagent; the internal results among ``messages``; and
    ``internal_channel`` — the state's channel, which holds those results
    and the ones compaction has removed since.
    """
    search: list[str] = []
    links: list[str] = []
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
            links.extend(search_result_links(message.content))
        elif kind == "internal_data":
            internal.append(text)
        else:
            mcp.append(McpResultSource(tool=name, text=text))
    cap = policy.max_source_chars
    internal = join_without_repeats(
        inherited_internal, join_without_repeats(internal, list(internal_channel))
    )
    return SignalSources(
        teacher_messages=_tail(teacher_messages, cap),
        search_results=_tail(search, cap),
        search_links=_tail(list(dict.fromkeys(links)), cap),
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
    "INTERNAL_DATA_CHANNEL",
    "INTERNAL_DATA_CHANNEL_CHARS",
    "SourceKind",
    "append_internal_data",
    "collect_signal_sources",
    "guard_history",
    "internal_data_channel",
    "internal_results",
    "join_without_repeats",
    "merge_teacher_messages",
    "result_source",
    "search_result_links",
    "teacher_channel",
    "thread_internal_data",
    "tool_origins",
]
