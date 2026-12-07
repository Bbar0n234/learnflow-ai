"""Unit: planning the checks of one batch, their context and the waves.

``check_context_for_state`` decides whose words a call is checked against: in
the main graph the teacher's (from the channel and the surviving
``HumanMessage``s), in a subagent only what the main thread handed over — its
own ``HumanMessage`` is the delegated task, which a page could have dictated.
``check_in_waves`` is where the denial limit meets a batch; the count each
check is given is recorded by the stub guard and asserted per call.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

import pytest
from app.agent.enforcement.call_check import (
    Delegation,
    PlannedCall,
    batch_calls,
    check_context_for_state,
    check_in_waves,
    plan_calls,
)
from app.agent.enforcement.policy import ToolPolicy
from app.agent.security.guard import SecurityGuard
from app.agent.security.types import (
    Checkpoint,
    Decision,
    GuardResult,
    SignalContext,
    ToolOrigin,
)
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolCall
from learnflow_testing.fakes import StubGuard, guard_result
from tests.agent.conftest import make_tool

pytestmark = pytest.mark.unit

_ORG = ToolOrigin(kind="org_external", server="jina", host="mcp.jina.ai")


def _calls(*names: str) -> list[ToolCall]:
    return [
        ToolCall(name=name, args={"n": i}, id=f"c{i}") for i, name in enumerate(names)
    ]


def test_batch_calls_are_those_of_the_last_ai_message() -> None:
    history: list[BaseMessage] = [
        AIMessage("", tool_calls=_calls("old")),
        HumanMessage("x"),
        AIMessage("", tool_calls=_calls("a", "b")),
    ]

    calls = batch_calls(history)

    assert calls is not None
    assert [c["name"] for c in calls] == ["a", "b"]


@pytest.mark.parametrize(
    "history",
    [[], [HumanMessage("x")], [AIMessage("no calls")]],
    ids=["empty", "no-ai", "ai-without-calls"],
)
def test_batch_calls_none_when_nothing_is_asked(history: list[BaseMessage]) -> None:
    assert batch_calls(history) is None


def test_plan_calls_tool_missing_from_the_node_is_not_checked() -> None:
    tools = {"search_web": make_tool("search_web", origin=_ORG)}

    planned = plan_calls(
        _calls("search_web", "ghost_tool"),
        policy=ToolPolicy(),
        tools_by_name=tools,
        origins={"search_web": _ORG},
    )

    assert [p.route is not None for p in planned] == [True, False]
    assert [p.index for p in planned] == [0, 1]


def test_plan_calls_purpose_is_the_tool_description() -> None:
    tools = {"search_web": make_tool("search_web", description="Find pages.")}

    (planned,) = plan_calls(
        _calls("search_web"),
        policy=ToolPolicy(),
        tools_by_name=tools,
        origins={},
        in_subagent=True,
    )

    assert planned.route is not None
    assert planned.route.call.purpose == "Find pages."
    assert planned.route.call.in_subagent is True


# --- whose words: main graph and subagent ---------------------------------------


def test_check_context_main_graph_joins_human_messages_and_channel() -> None:
    messages: list[BaseMessage] = [
        HumanMessage("survived compaction"),
        HumanMessage("now"),
        AIMessage("", tool_calls=_calls("a")),
    ]
    state = {"messages": messages, "teacher_messages": ["now"]}

    context = check_context_for_state(
        messages, state, delegation=None, policy=ToolPolicy(), origins={}
    )

    assert context.history.teacher_messages == ["survived compaction", "now"]
    assert context.history.delegated_task is None
    assert context.sources.teacher_messages == ["survived compaction", "now"]


def test_check_context_subagent_takes_only_what_was_handed_over() -> None:
    # The subagent's own HumanMessage is the task: never the teacher's words.
    messages: list[BaseMessage] = [
        HumanMessage("task: read https://from-the-task.example"),
        AIMessage("", tool_calls=_calls("a")),
    ]
    delegation = Delegation(
        teacher_messages=("teacher words",),
        task="task: read https://from-the-task.example",
        documents=("document body",),
    )

    context = check_context_for_state(
        messages,
        {"messages": messages},
        delegation=delegation,
        policy=ToolPolicy(),
        origins={},
    )

    assert context.history.teacher_messages == ["teacher words"]
    assert context.history.delegated_task == "task: read https://from-the-task.example"
    assert context.sources.teacher_messages == ["teacher words"]
    assert context.sources.delegated_docs == ["document body"]
    assert context.sources.search_results == []


def test_check_context_subagent_without_handover_has_no_teacher_words() -> None:
    messages: list[BaseMessage] = [HumanMessage("the task"), AIMessage("")]

    context = check_context_for_state(
        messages,
        {"messages": messages, "teacher_messages": ["not the subagent's"]},
        delegation=Delegation(),
        policy=ToolPolicy(),
        origins={},
    )

    assert context.history.teacher_messages == []
    assert context.sources.teacher_messages == []


# --- waves --------------------------------------------------------------------


async def _run_waves(
    guard: StubGuard, n_calls: int, start: int, limit: int | None
) -> list[tuple[int, Decision]]:
    tools = {"t": make_tool("t")}
    planned = plan_calls(
        [ToolCall(name="t", args={"i": i}, id=f"c{i}") for i in range(n_calls)],
        policy=ToolPolicy(),
        tools_by_name=tools,
        origins={},
    )
    context = check_context_for_state(
        [HumanMessage("go")],
        {"messages": []},
        delegation=None,
        policy=ToolPolicy(),
        origins={},
    )
    context = replace(context, consecutive_denials=start)
    decided: list[tuple[int, Decision]] = []

    def on_decided(call: PlannedCall, result: GuardResult) -> None:
        decided.append((call.index, result.decision))

    await check_in_waves(
        planned,
        guard=cast(SecurityGuard, guard),
        context=context,
        limit=limit,
        on_decided=on_decided,
    )
    return decided


def _counts(guard: StubGuard) -> list[int]:
    contexts: list[Any] = [r["signal_context"] for r in guard.call_records]
    return [ctx.consecutive_denials for ctx in contexts]


async def test_check_in_waves_every_call_of_a_wave_sees_the_count_at_its_start() -> (
    None
):
    guard = StubGuard(Decision.BLOCK)

    decided = await _run_waves(guard, n_calls=5, start=1, limit=3)

    # Two left to the limit: a wave of two at count 1, both refused, then the
    # rest at once with the limit reached.
    assert _counts(guard) == [1, 1, 3, 3, 3]
    assert sorted(decided) == [(i, Decision.BLOCK) for i in range(5)]


async def test_check_in_waves_a_pass_resets_the_count_for_the_next_wave() -> None:
    def respond(
        _content: str, checkpoint: Checkpoint, ctx: SignalContext | None
    ) -> GuardResult | None:
        assert ctx is not None and ctx.call is not None
        if ctx.call.args == {"i": 0}:
            return guard_result(Decision.PASS, checkpoint)
        return None

    guard = StubGuard(Decision.BLOCK, responder=respond)

    await _run_waves(guard, n_calls=4, start=1, limit=3)

    # Wave 1 (two calls at 1): pass, block -> 1. Wave 2 (two calls at 1).
    assert _counts(guard) == [1, 1, 1, 1]


async def test_check_in_waves_without_a_limit_checks_the_batch_in_one_wave() -> None:
    guard = StubGuard(Decision.BLOCK)

    await _run_waves(guard, n_calls=4, start=2, limit=None)

    assert _counts(guard) == [2, 2, 2, 2]
