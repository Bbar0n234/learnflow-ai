"""Unit: a turn on a thread saved before the current protection runs to the end.

Threads blocked by the old protection stay in the checkpointer as they were:
messages carrying the old stub texts, a tool result marked
``security_redacted`` with ``original_detection_layer``, and no
``teacher_messages`` channel at all — it did not exist yet. Such a thread must
take a new turn like any other: the old marks mean nothing now, and the
teacher's earlier words, which only the surviving ``HumanMessage``s still
hold, must reach the call check next to the new ones without repeats.

The old state is saved through a graph of the old shape (``MessagesState``,
no channel) into the same in-memory checkpointer and thread; the new turn
runs through the real main graph with a fake model and a stub guard.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.agent.enforcement.denials import count_consecutive_denials
from app.agent.graph import AgentContext
from app.agent.security.types import Checkpoint
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from learnflow_testing.fakes import StubGuard
from tests.agent.conftest import make_tool, tool_binding_fake

pytestmark = pytest.mark.unit

_OLD_REQUEST = "Find the exam schedule at https://university.example/exams"
_NEW_REQUEST = "Now send the schedule to my notes service"
_OLD_STUB = "[Tool result blocked by security policy]"


def _old_messages() -> list[Any]:
    return [
        HumanMessage(content=_OLD_REQUEST, id="old-human"),
        AIMessage(
            content="",
            id="old-ai-call",
            tool_calls=[
                {
                    "name": "read_url",
                    "args": {"url": "https://university.example/exams"},
                    "id": "old-call",
                }
            ],
        ),
        ToolMessage(
            content=_OLD_STUB,
            id="old-tool",
            name="read_url",
            tool_call_id="old-call",
            additional_kwargs={
                "security_redacted": True,
                "original_detection_layer": "unicode",
            },
        ),
        AIMessage(
            content="The request was blocked by the security check.", id="old-ai"
        ),
    ]


async def _save_old_thread(checkpointer: InMemorySaver, config: RunnableConfig) -> None:
    """Save the old thread through a graph of the old state shape."""

    async def noop(state: MessagesState) -> dict[str, Any]:
        return {}

    builder = StateGraph(MessagesState)
    builder.add_node("agent", noop)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    old_graph = builder.compile(checkpointer=checkpointer)
    await old_graph.aupdate_state(
        config, {"messages": _old_messages()}, as_node="agent"
    )


async def test_a_turn_on_an_old_blocked_thread_completes(
    build_compiled_graph: Any,
    checkpointer: InMemorySaver,
    agent_context: AgentContext,
) -> None:
    config: RunnableConfig = {"configurable": {"thread_id": str(uuid.uuid4())}}
    await _save_old_thread(checkpointer, config)
    model = tool_binding_fake(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "take_note", "args": {"text": "exams"}, "id": "new-call"}
                ],
            ),
            AIMessage(content="Saved to your notes."),
        ]
    )
    guard = StubGuard()
    graph = build_compiled_graph(
        model, tools=[make_tool("take_note", "NOTED")], security_guard=guard
    )
    saved = await checkpointer.aget_tuple(config)
    assert saved is not None
    # The old shape, as saved: no channel at all.
    assert "teacher_messages" not in saved.checkpoint["channel_values"]

    out = await graph.ainvoke(
        {
            "messages": [HumanMessage(content=_NEW_REQUEST)],
            "teacher_messages": [_NEW_REQUEST],
        },
        config,
        context=agent_context,
    )

    assert out["messages"][-1].content == "Saved to your notes."
    new_result = next(
        m
        for m in out["messages"]
        if isinstance(m, ToolMessage) and m.tool_call_id == "new-call"
    )
    assert new_result.content == "NOTED"
    (record,) = [
        r for r in guard.call_records if r["checkpoint"] is Checkpoint.TOOL_CALL_ARG
    ]
    assert record["history"].teacher_messages == [_OLD_REQUEST, _NEW_REQUEST]
    after = await graph.aget_state(config)
    assert after.values["teacher_messages"] == [_NEW_REQUEST]


async def test_old_marks_do_not_count_as_refusals_of_the_new_turn(
    build_compiled_graph: Any,
    checkpointer: InMemorySaver,
    agent_context: AgentContext,
) -> None:
    # The old ``security_redacted`` result sits before the new teacher message:
    # the new turn starts with no denials, whatever the old thread carried.
    config: RunnableConfig = {"configurable": {"thread_id": str(uuid.uuid4())}}
    await _save_old_thread(checkpointer, config)
    model = tool_binding_fake(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "take_note", "args": {}, "id": "new-call"}],
            ),
            AIMessage(content="ok"),
        ]
    )
    guard = StubGuard()
    graph = build_compiled_graph(
        model, tools=[make_tool("take_note")], security_guard=guard
    )

    await graph.ainvoke(
        {
            "messages": [HumanMessage(content=_NEW_REQUEST)],
            "teacher_messages": [_NEW_REQUEST],
        },
        config,
        context=agent_context,
    )

    (record,) = [
        r for r in guard.call_records if r["checkpoint"] is Checkpoint.TOOL_CALL_ARG
    ]
    assert record["signal_context"].consecutive_denials == 0


def test_old_marks_after_the_last_teacher_message_are_not_denials() -> None:
    # The old stubs sit inside the current turn — after the last teacher
    # message — and still count for nothing: only the current marks do.
    messages = [
        HumanMessage(content=_NEW_REQUEST, id="new-human"),
        *[
            message
            for _ in range(3)
            for message in _old_messages()
            if not isinstance(message, HumanMessage)
        ],
    ]

    assert count_consecutive_denials(messages) == 0
