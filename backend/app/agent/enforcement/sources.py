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
are written by the page's author. A block is read with a bounded parser of
its own and has to be exactly a result or a list of results; anything the
page's author could have bent — a repeated field, a nested value, a line
break the search service did not write — leaves the block without links.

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

import re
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

# Search output is read as YAML, one text block at a time. The text of a
# block is partly the page author's (title, snippet), so reading it is
# bounded on every side: a block that is longer, opens more brackets, holds
# more nodes or nests deeper than a list of results does is not read and
# gives no links.
_MAX_SEARCH_BLOCK_CHARS = 20_000
_MAX_SEARCH_BLOCK_NODES = 2_000
_MAX_OPEN_BRACKETS = 8
# A mapping with a list of results, each a mapping.
_MAX_NESTING = 3
_LINK_FIELD = "url"
_RESULTS_FIELD = "results"
_OPENING_BRACKETS = "[{"
_CLOSING_BRACKETS = "]}"
# Characters the parser takes for a line break although a YAML emitter may
# leave them inside a plain scalar: a title holding one would otherwise go
# on as a line of its own, with fields of its own.
_FOREIGN_LINE_BREAKS = re.compile("[\x85\u2028\u2029]|\r(?!\n)")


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


class _NotSearchOutputError(Exception):
    """The block is not plain YAML of the shape a search service writes."""


def _opens_too_many_brackets(text: str) -> bool:
    """Whether ``text`` ever has more than ``_MAX_OPEN_BRACKETS`` brackets open.

    Checked before parsing: the parser's work on flow collections grows
    with their depth times their length.
    """
    depth = 0
    for char in text:
        if char in _OPENING_BRACKETS:
            depth += 1
            if depth > _MAX_OPEN_BRACKETS:
                return True
        elif char in _CLOSING_BRACKETS and depth:
            depth -= 1
    return False


def _read_plain_yaml(text: str) -> Any:
    """One YAML document as strings, lists and mappings — or an error.

    The events of the pure-Python parser are walked with an explicit stack,
    so nesting costs no recursion and the walk stops at the first thing a
    search service does not write: a second document, an anchor, an alias or
    a tag, a key that is not a string, a key repeated within its mapping,
    nesting past ``_MAX_NESTING``, more than ``_MAX_SEARCH_BLOCK_NODES``
    nodes. Every scalar stays a string: nothing becomes a date or a number.
    """
    root: Any = None
    documents = 0
    nodes = 0
    # Open collections, innermost last; a mapping comes with the key that
    # waits for its value.
    open_nodes: list[tuple[Any, list[str]]] = []

    def place(value: Any) -> None:
        nonlocal root
        if not open_nodes:
            root = value
            return
        parent, waiting_key = open_nodes[-1]
        if isinstance(parent, list):
            parent.append(value)
        elif waiting_key:
            parent[waiting_key.pop()] = value
        elif isinstance(value, str) and value not in parent:
            waiting_key.append(value)
        else:
            raise _NotSearchOutputError

    for event in yaml.parse(text, Loader=yaml.BaseLoader):
        if isinstance(event, yaml.DocumentStartEvent):
            documents += 1
            if documents > 1:
                raise _NotSearchOutputError
        elif isinstance(event, yaml.CollectionEndEvent):
            open_nodes.pop()
        elif isinstance(event, yaml.NodeEvent):
            nodes += 1
            if (
                nodes > _MAX_SEARCH_BLOCK_NODES
                or isinstance(event, yaml.AliasEvent)
                or event.anchor is not None
                or getattr(event, "tag", None) is not None
            ):
                raise _NotSearchOutputError
            if isinstance(event, yaml.ScalarEvent):
                place(event.value)
                continue
            if len(open_nodes) >= _MAX_NESTING:
                raise _NotSearchOutputError
            collection: Any = [] if isinstance(event, yaml.SequenceStartEvent) else {}
            place(collection)
            open_nodes.append((collection, []))
    return root


def _is_result(node: Any) -> bool:
    """A search result: a mapping whose every field is a plain string."""
    return isinstance(node, dict) and all(
        isinstance(value, str) for value in node.values()
    )


def _results_of(data: Any) -> list[dict[str, str]]:
    """The results a parsed block holds; ``[]`` unless it is exactly their shape.

    Three shapes: one result; a list of results; a mapping with a list of
    results under the results field and plain strings under the others. A
    value nested where a string is expected means the block is not what the
    search service writes, and nothing is taken from it.
    """
    if _is_result(data):
        return [data]
    if isinstance(data, dict):
        results = data.get(_RESULTS_FIELD)
        rest = {key: value for key, value in data.items() if key != _RESULTS_FIELD}
        if not isinstance(results, list) or not _is_result(rest):
            return []
        items: list[Any] = results
    elif isinstance(data, list):
        items = data
    else:
        return []
    return items if all(_is_result(item) for item in items) else []


def _block_links(text: str) -> list[str]:
    """Result links of one block of search output.

    Anything but the shapes of :func:`_results_of` — text that is not YAML,
    another layout, a block past the bounds — gives no links.
    """
    if len(text) > _MAX_SEARCH_BLOCK_CHARS:
        return []
    text = _FOREIGN_LINE_BREAKS.sub(" ", text)
    if _opens_too_many_brackets(text):
        return []
    try:
        data = _read_plain_yaml(text)
    except (yaml.YAMLError, _NotSearchOutputError, RecursionError):
        return []
    return [link for result in _results_of(data) if (link := result.get(_LINK_FIELD))]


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
