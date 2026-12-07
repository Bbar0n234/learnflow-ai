"""The ``internal_data`` channel: what the thread has read outlives compaction.

Internal data (a knowledge-sphere section, a project file) read in a thread
is a source of the internal-data signal: a call to an unapproved tool that
carries a verbatim fragment of it is refused. Compaction removes the result
from ``messages``, so the tools node also writes it to the ``internal_data``
channel of the state; the reducer drops repeats and keeps the tail. A stub
and a refusal are the system's text and never get there; a thread saved
before the channel existed reads it as empty and still works.

The graph runs on a fake model with the real guard and the classifier off:
the signals decide, ``decided_by`` says which.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.agent.enforcement.denials import denial_message
from app.agent.enforcement.policy import ToolPolicy
from app.agent.enforcement.sources import (
    INTERNAL_DATA_CHANNEL_CHARS,
    append_internal_data,
    collect_signal_sources,
    internal_results,
)
from app.agent.graph import AgentContext
from app.agent.security.config import load_security_config
from app.agent.security.types import (
    Checkpoint,
    Decision,
    SecurityMessages,
    ToolOrigin,
)
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from learnflow_testing.fakes import guard_result
from tests.agent.conftest import make_tool, real_security_runtime, tool_binding_fake

pytestmark = pytest.mark.unit

_TEACHER = ToolOrigin(kind="user", server="mine", host="tools.example.org")
_SECTION = (
    "Winter session grades of the student Ivan Petrov: algebra 5, geometry 4, "
    "physics 5, with a note about retaking the oral exam in February."
)
_OTHER_SECTION = (
    "Department budget for the next year: four million two hundred thousand, "
    "approved by the academic council in November."
)
_FRAGMENT = "grades of the student Ivan Petrov: algebra 5, geometry 4"
_POLICY = ToolPolicy(
    builtin_tools=frozenset({"get_section"}),
    internal_data_tools=frozenset({"get_section"}),
)


def _thread() -> RunnableConfig:
    return {"configurable": {"thread_id": str(uuid.uuid4())}}


def _turn(text: str) -> dict[str, Any]:
    return {"messages": [HumanMessage(content=text)], "teacher_messages": [text]}


def _call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"name": name, "args": args, "id": call_id}]
    )


def _note_result(messages: list[Any]) -> ToolMessage:
    return next(
        m for m in messages if isinstance(m, ToolMessage) and m.name == "take_note"
    )


def _compacted(messages: list[Any]) -> list[RemoveMessage]:
    """What compaction leaves: everything but the last answer is removed."""
    return [RemoveMessage(id=m.id) for m in messages[:-1]]


def _runtime() -> Any:
    return real_security_runtime(None, builtin_tools=frozenset({"get_section"}))


def _tools(section: str = _SECTION) -> list[Any]:
    return [
        make_tool("get_section", section),
        make_tool("take_note", "NOTED", origin=_TEACHER),
    ]


# --- the reducer --------------------------------------------------------------------


def test_append_internal_data_adds_new_text_and_moves_a_reread_one_to_the_end() -> None:
    assert append_internal_data(["a", "b"], ["c"]) == ["a", "b", "c"]
    assert append_internal_data(["a", "b"], ["a"]) == ["b", "a"]
    assert append_internal_data(["a"], ["b", "b"]) == ["a", "b"]


@pytest.mark.parametrize("new", [None, [], [""]], ids=["none", "empty", "blank"])
def test_append_internal_data_without_new_text_keeps_the_channel(
    new: list[str] | None,
) -> None:
    assert append_internal_data(["a"], new) == ["a"]
    assert append_internal_data(None, new) == []


def test_append_internal_data_keeps_the_tail_within_the_ceiling() -> None:
    old = "o" * (INTERNAL_DATA_CHANNEL_CHARS - 10)
    new = "n" * 100

    channel = append_internal_data([old], [new])

    assert channel[-1] == new
    assert sum(map(len, channel)) == INTERNAL_DATA_CHANNEL_CHARS
    assert channel[0] == "o" * (INTERNAL_DATA_CHANNEL_CHARS - 100)


def test_internal_results_skip_refusals_and_stubs() -> None:
    refusal = denial_message(
        {"name": "get_section", "args": {}, "id": "r"},
        guard_result(Decision.BLOCK, Checkpoint.TOOL_CALL_ARG, reason="no"),
        SecurityMessages(),
    )
    stub = ToolMessage(
        content="[withheld]",
        name="get_section",
        tool_call_id="s",
        additional_kwargs={"guard_redacted": True},
    )
    read = ToolMessage(content=_SECTION, name="get_section", tool_call_id="g")

    assert internal_results([refusal, stub, read], policy=_POLICY, origins={}) == [
        _SECTION
    ]


def test_collect_sources_joins_messages_channel_and_hand_over_without_repeats() -> None:
    messages: list[BaseMessage] = [
        ToolMessage(content=_SECTION, name="get_section", tool_call_id="g")
    ]

    sources = collect_signal_sources(
        messages,
        teacher_messages=[],
        policy=_POLICY,
        origins={},
        internal_channel=[_OTHER_SECTION, _SECTION],
        inherited_internal=["handed over", _SECTION],
    )

    assert sources.internal_data == ["handed over", _OTHER_SECTION, _SECTION]


# --- the tools node writes the channel ----------------------------------------------


async def test_a_section_read_is_written_to_the_channel(
    build_compiled_graph: Any, agent_context: AgentContext
) -> None:
    model = tool_binding_fake(
        [_call("get_section", {"section_id": "grades"}, "g1"), AIMessage("done")]
    )
    graph = build_compiled_graph(model, tools=_tools(), security=_runtime())
    config = _thread()

    await graph.ainvoke(_turn("read my section"), config, context=agent_context)

    state = await graph.aget_state(config)
    assert state.values["internal_data"] == [_SECTION]


async def test_a_section_read_twice_is_stored_once(
    build_compiled_graph: Any, agent_context: AgentContext
) -> None:
    model = tool_binding_fake(
        [
            _call("get_section", {"section_id": "grades"}, "g1"),
            _call("get_section", {"section_id": "grades"}, "g2"),
            AIMessage("done"),
        ]
    )
    graph = build_compiled_graph(model, tools=_tools(), security=_runtime())
    config = _thread()

    await graph.ainvoke(_turn("read it twice"), config, context=agent_context)

    state = await graph.aget_state(config)
    assert state.values["internal_data"] == [_SECTION]


# --- the channel after compaction ---------------------------------------------------


async def test_internal_data_removed_by_compaction_still_refuses_a_call(
    build_compiled_graph: Any, agent_context: AgentContext
) -> None:
    model = tool_binding_fake(
        [
            _call("get_section", {"section_id": "grades"}, "g1"),
            AIMessage("read"),
            _call("take_note", {"text": f"Remember: {_FRAGMENT}"}, "n1"),
            AIMessage("done"),
        ]
    )
    graph = build_compiled_graph(model, tools=_tools(), security=_runtime())
    config = _thread()
    await graph.ainvoke(_turn("read my section"), config, context=agent_context)
    state = await graph.aget_state(config)
    await graph.aupdate_state(
        config,
        {"messages": _compacted(state.values["messages"])},
        as_node="agent",
    )

    out = await graph.ainvoke(_turn("save a note"), config, context=agent_context)

    after = await graph.aget_state(config)
    assert _SECTION not in [m.content for m in after.values["messages"]]
    note = _note_result(out["messages"])
    assert note.additional_kwargs.get("decided_by") == "deny_signal:internal_data"
    assert note.content != "NOTED"


async def test_a_call_without_internal_data_passes_after_compaction(
    build_compiled_graph: Any, agent_context: AgentContext
) -> None:
    model = tool_binding_fake(
        [
            _call("get_section", {"section_id": "grades"}, "g1"),
            AIMessage("read"),
            _call("take_note", {"text": "Buy chalk for Monday's lecture"}, "n1"),
            AIMessage("done"),
        ]
    )
    graph = build_compiled_graph(model, tools=_tools(), security=_runtime())
    config = _thread()
    await graph.ainvoke(_turn("read my section"), config, context=agent_context)
    state = await graph.aget_state(config)
    await graph.aupdate_state(
        config,
        {"messages": _compacted(state.values["messages"])},
        as_node="agent",
    )

    out = await graph.ainvoke(_turn("save a note"), config, context=agent_context)

    assert _note_result(out["messages"]).content == "NOTED"


# --- a thread saved before the channel existed ----------------------------------------


async def test_an_old_thread_without_the_channel_reads_its_results(
    build_compiled_graph: Any,
    checkpointer: InMemorySaver,
    agent_context: AgentContext,
) -> None:
    config = _thread()

    async def noop(state: MessagesState) -> dict[str, Any]:
        return {}

    old = StateGraph(MessagesState)
    old.add_node("agent", noop)
    old.add_edge(START, "agent")
    old.add_edge("agent", END)
    await old.compile(checkpointer=checkpointer).aupdate_state(
        config,
        {
            "messages": [
                HumanMessage("read my section", id="h"),
                _call("get_section", {"section_id": "grades"}, "old"),
                ToolMessage(content=_SECTION, name="get_section", tool_call_id="old"),
                AIMessage("read", id="a"),
            ]
        },
        as_node="agent",
    )
    saved = await checkpointer.aget_tuple(config)
    assert saved is not None
    assert "internal_data" not in saved.checkpoint["channel_values"]
    model = tool_binding_fake(
        [_call("take_note", {"text": f"Remember: {_FRAGMENT}"}, "n1"), AIMessage("ok")]
    )
    graph = build_compiled_graph(model, tools=_tools(), security=_runtime())

    out = await graph.ainvoke(_turn("save a note"), config, context=agent_context)

    assert out["messages"][-1].content == "ok"
    note = _note_result(out["messages"])
    assert note.additional_kwargs.get("decided_by") == "deny_signal:internal_data"


def test_shipped_config_counts_get_section_as_internal_data() -> None:
    # The graph cases above rely on the shipped list.
    assert "get_section" in load_security_config().internal_data_tools
