"""Checking the calls of one batch before they run: the plan, the context, the waves.

The tools node asks three things here and keeps only the running of tools:

* :func:`plan_calls` — how each call of the batch is checked, if at all;
* :func:`check_context_for_state` — what every check of the batch reads: the
  teacher's words, the signal sources and the denials so far in the turn —
  taken from the graph state, or, in a subagent, partly from its
  :class:`Delegation`;
* :func:`check_in_waves` — the checks themselves, wave after wave, with the
  denial count carried from one wave to the next.

A batch that cannot be split into single calls is refused whole by
:func:`deny_batch`: the denial of each checked call is recorded by the guard,
its unchecked neighbours get the same text.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, ToolCall, ToolMessage
from langchain_core.tools import BaseTool

from app.agent.enforcement.denials import (
    advance_denials,
    count_consecutive_denials,
    counted_decisions,
    denial_message,
    next_wave,
)
from app.agent.enforcement.policy import CallRoute, SecurityRuntime, ToolPolicy
from app.agent.enforcement.sources import (
    collect_signal_sources,
    guard_history,
    internal_data_channel,
    merge_teacher_messages,
    teacher_channel,
)
from app.agent.security.content import render_call_content
from app.agent.security.guard import SecurityGuard
from app.agent.security.types import (
    DECIDED_BY_FAIL_MODE,
    Checkpoint,
    Decision,
    GuardHistory,
    GuardResult,
    SignalContext,
    SignalSources,
    ToolOrigin,
)

# ``agent.guard.degraded`` reason of a batch refused because it cannot be split.
BATCH_UNSPLITTABLE = "batch_unsplittable"


@dataclass(frozen=True)
class PlannedCall:
    """One call of the batch, its place in the model's order and its route."""

    index: int
    tool_call: ToolCall
    route: CallRoute | None


@dataclass(frozen=True)
class Delegation:
    """What a subagent's call check reads from outside the subagent's own state.

    ``teacher_messages`` — the teacher's words of the main thread: the
    subagent's own ``HumanMessage`` is the delegated task, not the teacher's,
    so its calls are checked against these and nothing else. ``task`` — the
    main agent's delegated task without the documents: a hint about the
    context for the classifier, never a source of the call signals.
    ``documents`` — the texts of the delegated documents: a source of the
    internal-data signal. ``internal_data`` — the internal data the main
    thread had read by the time it started the subagent: the same signal's
    source, so what the main agent read cannot leave through a subagent's
    call either. It can only refuse a call, never let one pass.

    The empty value checks a subagent's calls against no teacher's words at
    all — the closed side, when nothing was handed over.
    """

    teacher_messages: tuple[str, ...] = ()
    task: str | None = None
    documents: tuple[str, ...] = ()
    internal_data: tuple[str, ...] = ()


@dataclass(frozen=True)
class CallCheckContext:
    """What every check of one batch reads; the same for all its calls."""

    history: GuardHistory
    sources: SignalSources
    consecutive_denials: int


def batch_calls(history: Sequence[BaseMessage]) -> list[ToolCall] | None:
    """The calls ``ToolNode`` would execute: those of the last ``AIMessage``.

    ``None`` — there is no such message or it asks for nothing.
    """
    for message in reversed(history):
        if isinstance(message, AIMessage):
            return list(message.tool_calls) or None
    return None


def plan_calls(
    tool_calls: Sequence[ToolCall],
    *,
    policy: ToolPolicy,
    tools_by_name: Mapping[str, BaseTool],
    origins: Mapping[str, ToolOrigin | None],
    in_subagent: bool = False,
) -> list[PlannedCall]:
    """Route every call of the batch.

    A call to a tool the node does not have is not checked: nothing runs,
    ``ToolNode`` answers it with an error of its own.
    """
    planned: list[PlannedCall] = []
    for index, tool_call in enumerate(tool_calls):
        tool = tools_by_name.get(tool_call["name"])
        route = (
            None
            if tool is None
            else policy.route_call(
                tool_call,
                origin=origins.get(tool_call["name"]),
                purpose=tool.description or "",
                in_subagent=in_subagent,
            )
        )
        planned.append(PlannedCall(index=index, tool_call=tool_call, route=route))
    return planned


def build_check_context(
    messages: Sequence[BaseMessage],
    *,
    teacher_messages: Sequence[str],
    policy: ToolPolicy,
    origins: Mapping[str, ToolOrigin | None],
    delegated_task: str | None = None,
    delegated_docs: Sequence[str] = (),
    internal_channel: Sequence[str] = (),
    inherited_internal: Sequence[str] = (),
) -> CallCheckContext:
    """The teacher's words, the sources and the denial count of the turn."""
    return CallCheckContext(
        history=guard_history(teacher_messages, delegated_task),
        sources=collect_signal_sources(
            messages,
            teacher_messages=teacher_messages,
            policy=policy,
            origins=origins,
            delegated_docs=delegated_docs,
            internal_channel=internal_channel,
            inherited_internal=inherited_internal,
        ),
        consecutive_denials=count_consecutive_denials(messages),
    )


def check_context_for_state(
    messages: Sequence[BaseMessage],
    state: Any,
    *,
    delegation: Delegation | None,
    policy: ToolPolicy,
    origins: Mapping[str, ToolOrigin | None],
) -> CallCheckContext:
    """The check context of a graph's batch.

    The main graph (``delegation`` is ``None``) joins the teacher's words from
    its ``HumanMessage``s and the ``teacher_messages`` channel, and the
    internal data from its results and the ``internal_data`` channel. A
    subagent takes the teacher's words, the task, the documents and the main
    thread's internal data from its ``delegation``; the denial count is the
    subagent's own, within its run.
    """
    if delegation is None:
        return build_check_context(
            messages,
            teacher_messages=merge_teacher_messages(messages, teacher_channel(state)),
            policy=policy,
            origins=origins,
            internal_channel=internal_data_channel(state),
        )
    return build_check_context(
        messages,
        teacher_messages=delegation.teacher_messages,
        policy=policy,
        origins=origins,
        delegated_task=delegation.task,
        delegated_docs=delegation.documents,
        inherited_internal=delegation.internal_data,
    )


def _signal_context(
    route: CallRoute, context: CallCheckContext, consecutive_denials: int
) -> SignalContext:
    return SignalContext(
        call=route.call,
        sources=context.sources,
        consecutive_denials=consecutive_denials,
    )


async def _check(
    guard: SecurityGuard,
    route: CallRoute,
    context: CallCheckContext,
    consecutive_denials: int,
) -> GuardResult:
    return await guard.check(
        render_call_content(route.call),
        route.checkpoint,
        history=context.history,
        signal_context=_signal_context(route, context, consecutive_denials),
    )


async def check_in_waves(
    planned: Sequence[PlannedCall],
    *,
    guard: SecurityGuard,
    context: CallCheckContext,
    limit: int | None,
    on_decided: Callable[[PlannedCall, GuardResult], None],
) -> None:
    """Check the routed calls wave by wave, in the model's order.

    A wave is as large as what is left to the limit; its calls are checked
    together, each with the count as it stood when the wave began, and
    ``on_decided`` hears each decision the moment it is made — so a passed
    call starts running without waiting for its neighbours. The count moves
    on by the wave's decisions in order before the next wave; a free pass
    leaves it as it was.

    When one check of a wave fails — or the node is cancelled — the checking
    is closed: the other checks of the wave are cancelled and awaited, and
    none of them reaches ``on_decided`` afterwards. A call must not start
    running once its node has already failed. The checking closes before
    any other check hears of it: a failing check closes it on its way out,
    and a cancelled node closes it before it cancels the checks — so a check
    that answers despite being cancelled finds it closed already.
    """
    pending = [(p, p.route) for p in planned if p.route is not None]
    consecutive = context.consecutive_denials
    closed = False

    async def decide(call: PlannedCall, route: CallRoute, count: int) -> GuardResult:
        nonlocal closed
        try:
            result = await _check(guard, route, context, count)
        except BaseException:
            closed = True
            raise
        if not closed:
            on_decided(call, result)
        return result

    while pending:
        wave, pending = next_wave(pending, consecutive, limit)
        checks = [
            asyncio.ensure_future(decide(call, route, consecutive))
            for call, route in wave
        ]
        try:
            # ``wait`` and not ``gather``: when the node is cancelled, ``wait``
            # is interrupted without touching the checks, so the handler
            # below closes the checking first and cancels them after.
            await asyncio.wait(checks, return_when=asyncio.FIRST_EXCEPTION)
            # A finished check that failed raises here; without a failure
            # every check of the wave has finished.
            results = [check.result() for check in checks if check.done()]
        except BaseException:
            closed = True
            for check in checks:
                check.cancel()
            await asyncio.gather(*checks, return_exceptions=True)
            raise
        consecutive = advance_denials(consecutive, counted_decisions(results))


async def deny_batch(
    planned: Sequence[PlannedCall],
    *,
    security: SecurityRuntime,
    context: CallCheckContext,
) -> list[ToolMessage]:
    """Refuse a batch that cannot be split, in the model's order.

    Each checked call's denial is recorded by the guard (its checkpoint's
    event, ``agent.guard.degraded`` and the input log line); an unchecked
    neighbour gets the same text and no event of its own.
    """
    unchecked = GuardResult(
        decision=Decision.BLOCK,
        reason=security.messages.check_unavailable,
        decided_by=DECIDED_BY_FAIL_MODE,
        checkpoint=Checkpoint.TOOL_CALL_ARG,
    )
    denials: list[ToolMessage] = []
    for call in planned:
        result = unchecked
        if call.route is not None:
            result = await security.guard.deny_unchecked(
                render_call_content(call.route.call),
                call.route.checkpoint,
                degraded_reason=BATCH_UNSPLITTABLE,
                signal_context=_signal_context(
                    call.route, context, context.consecutive_denials
                ),
            )
        denials.append(denial_message(call.tool_call, result, security.messages))
    return denials


__all__ = [
    "BATCH_UNSPLITTABLE",
    "CallCheckContext",
    "Delegation",
    "PlannedCall",
    "batch_calls",
    "build_check_context",
    "check_context_for_state",
    "check_in_waves",
    "deny_batch",
    "plan_calls",
]
