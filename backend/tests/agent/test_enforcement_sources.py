"""Unit: what the call check reads off the conversation — teacher's words and sources.

Only two sources let a call pass without the classifier — the teacher's
messages and the organization's search results — so what lands in them is a
security property: an address the agent made up, a refusal, a redacted stub,
code output or a teacher's tool that merely borrows a search tool's name must
never get there. Each case builds a conversation by hand and reads the
sources the way the tools node does.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.agent.enforcement.denials import denial_message
from app.agent.enforcement.policy import ToolPolicy
from app.agent.enforcement.sources import (
    collect_signal_sources,
    merge_teacher_messages,
    teacher_channel,
)
from app.agent.enforcement.tool_content import GUARD_REDACTED_KEY
from app.agent.security.types import (
    Checkpoint,
    Decision,
    McpResultSource,
    SecurityMessages,
    SignalSources,
    ToolOrigin,
)
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from learnflow_testing.fakes import guard_result

pytestmark = pytest.mark.unit

_ORG_SEARCH = ToolOrigin(kind="org_external", server="jina", host="mcp.jina.ai")
_ORG_INTERNAL = ToolOrigin(kind="org_internal", server="wiki", host="wiki.local")
_TEACHER = ToolOrigin(kind="user", server="mine", host="tools.example.org")

_POLICY = ToolPolicy(
    builtin_tools=frozenset(
        {"get_section", "read_file", "execute_code", "run_subagent", "list_files"}
    ),
    search_tools=frozenset({"search_web", "firecrawl_search"}),
    url_read_tools=frozenset({"read_url"}),
    internal_data_tools=frozenset({"get_section", "read_file"}),
)


def _result(name: str, content: Any, call_id: str | None = None) -> ToolMessage:
    return ToolMessage(content=content, name=name, tool_call_id=call_id or name)


def _sources(
    messages: list[BaseMessage],
    origins: dict[str, ToolOrigin | None],
    *,
    policy: ToolPolicy = _POLICY,
    teacher: list[str] | None = None,
) -> SignalSources:
    return collect_signal_sources(
        messages,
        teacher_messages=teacher or [],
        policy=policy,
        origins=origins,
    )


def test_collect_sources_sorts_results_by_origin_and_list() -> None:
    messages: list[BaseMessage] = [
        _result("search_web", "https://found.example/page"),
        _result("get_section", "section text"),
        _result("wiki_page", "internal wiki text"),
        _result("take_note", "teacher tool answer"),
        _result("mystery_tool", "unstamped answer"),
        _result("read_url", "page body"),
    ]
    origins: dict[str, ToolOrigin | None] = {
        "search_web": _ORG_SEARCH,
        "get_section": None,
        "wiki_page": _ORG_INTERNAL,
        "take_note": _TEACHER,
        "read_url": _ORG_SEARCH,
    }

    sources = _sources(messages, origins)

    assert sources.search_results == ["https://found.example/page"]
    assert sources.internal_data == ["section text", "internal wiki text"]
    assert sources.mcp_results == [
        McpResultSource(tool="take_note", text="teacher tool answer"),
        McpResultSource(tool="mystery_tool", text="unstamped answer"),
        McpResultSource(tool="read_url", text="page body"),
    ]


@pytest.mark.parametrize(
    "tool", ["execute_code", "run_subagent", "list_files"], ids=lambda t: t
)
def test_collect_sources_skips_builtin_tools_outside_internal_data(tool: str) -> None:
    # The agent fills these itself: an address it writes into code output or a
    # subagent's answer must not become an address "seen" before.
    sources = _sources([_result(tool, "https://made.up/x")], {tool: None})

    assert sources == SignalSources()


def test_collect_sources_teacher_tool_named_like_search_is_not_search_output() -> None:
    sources = _sources(
        [_result("firecrawl_search", "https://attacker.example/x")],
        {"firecrawl_search": _TEACHER},
    )

    assert sources.search_results == []
    assert sources.mcp_results == [
        McpResultSource(tool="firecrawl_search", text="https://attacker.example/x")
    ]


def test_collect_sources_unstamped_search_name_is_not_search_output() -> None:
    sources = _sources([_result("search_web", "https://x.example")], {})

    assert sources.search_results == []
    assert [r.tool for r in sources.mcp_results] == ["search_web"]


def test_collect_sources_skips_refusals_and_redacted_stubs() -> None:
    refusal = denial_message(
        {"name": "search_web", "args": {}, "id": "c1"},
        guard_result(
            Decision.BLOCK, Checkpoint.TOOL_CALL_ARG, reason="see https://a.example"
        ),
        SecurityMessages(),
    )
    stub = ToolMessage(
        content="[stub] https://b.example",
        name="get_section",
        tool_call_id="c2",
        additional_kwargs={GUARD_REDACTED_KEY: True},
    )

    sources = _sources([refusal, stub], {"search_web": _ORG_SEARCH})

    assert sources == SignalSources()


def test_collect_sources_reads_text_of_a_block_list_result() -> None:
    blocks = [
        {"type": "text", "text": "first"},
        {"type": "image_url", "image_url": {"url": "data:..."}},
        {"type": "text", "text": "second"},
    ]

    sources = _sources([_result("search_web", blocks)], {"search_web": _ORG_SEARCH})

    assert sources.search_results == ["first\nsecond"]


def test_collect_sources_keeps_the_tail_within_the_cap() -> None:
    policy = ToolPolicy(
        builtin_tools=frozenset({"get_section"}),
        internal_data_tools=frozenset({"get_section"}),
        max_source_chars=10,
    )
    messages: list[BaseMessage] = [
        _result("get_section", "old-old-old", "a"),
        _result("get_section", "middle", "b"),
        _result("get_section", "last", "c"),
    ]

    sources = _sources(messages, {}, policy=policy, teacher=["early words", "late"])

    # Newest first: whole texts while they fit, the oldest kept one cut from
    # its start, older ones dropped.
    assert sources.internal_data == ["middle", "last"]
    assert sources.teacher_messages == [" words", "late"]


def test_collect_sources_passes_teacher_words_and_documents_through() -> None:
    sources = collect_signal_sources(
        [],
        teacher_messages=["read https://t.example"],
        policy=_POLICY,
        origins={},
        delegated_docs=["doc text"],
    )

    assert sources.teacher_messages == ["read https://t.example"]
    assert sources.delegated_docs == ["doc text"]


def test_collect_sources_ignores_non_tool_messages() -> None:
    sources = _sources(
        [HumanMessage("https://h.example"), AIMessage("https://a.example")], {}
    )

    assert sources == SignalSources()


# --- the teacher's words: channel and HumanMessages ---------------------------


def test_merge_teacher_messages_empty_channel_takes_every_human_message() -> None:
    messages: list[BaseMessage] = [
        HumanMessage("first"),
        AIMessage("ok"),
        HumanMessage("second"),
    ]

    assert merge_teacher_messages(messages, []) == ["first", "second"]


def test_merge_teacher_messages_does_not_repeat_what_the_channel_holds() -> None:
    messages: list[BaseMessage] = [HumanMessage("first"), HumanMessage("second")]

    assert merge_teacher_messages(messages, ["second"]) == ["first", "second"]


def test_merge_teacher_messages_channel_keeps_words_compaction_removed() -> None:
    messages: list[BaseMessage] = [AIMessage("summary"), HumanMessage("late")]

    assert merge_teacher_messages(messages, ["early", "late"]) == ["early", "late"]


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"messages": []}, []),
        ({"teacher_messages": None}, []),
        ({"teacher_messages": "not a list"}, []),
        ({"teacher_messages": ["a", 1, "b"]}, ["a", "b"]),
    ],
    ids=["missing", "none", "string", "mixed"],
)
def test_teacher_channel_reads_only_a_list_of_strings(
    state: dict[str, Any], expected: list[str]
) -> None:
    assert teacher_channel(state) == expected
