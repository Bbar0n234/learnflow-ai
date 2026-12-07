"""Shared ToolNode/guard building blocks for the main graph and subagent graphs.

Extracted out of ``app.agent.graph`` so that
``app.agent.subagents.graph`` can reuse them without a circular import:
``app.agent.graph`` itself imports ``app.agent.tools.ks_helpers``, and
``app.agent.tools.__init__`` eagerly imports ``app.agent.tools.subagents``,
which imports ``app.agent.subagents`` (package) -> ``subagents.runner`` ->
``subagents.graph`` — so a subagent-graph module reaching back into
``app.agent.graph`` at import time deadlocks on a partially-initialized
module. This module has no dependency on ``app.agent.tools``/
``app.agent.subagents``, so both graph builders can import it safely.

Before a call runs, a call that sends data out or changes what the agent
keeps is checked (``tool_call_arg`` or ``state_change``); a refused call is
not executed and answers the agent with an error result carrying the reason,
while its neighbours run and the turn goes on. After a call runs, its result
is cleaned of invisible characters and, unless it comes from an internal
organization server, checked at ``tool_result``: an injection swaps the
content for a stub, the part of an overlong result the check did not read is
cut out, and the cycle continues. Both graphs reuse the same building block,
:func:`execute_tools_guarded`, once per tool call — see its docstring for why
that node and not the next one, and why per call and not per batch. What is
checked and how is decided in ``app.agent.enforcement``; this module runs
the tools around those decisions.

Layering: this is an *enforcement adapter* over the security engine
(``app.agent.security`` — detectors, classifier, ``SecurityGuard``), not part
of the engine itself. Living at the ``app/agent/`` level next to the graphs
it protects is deliberate; see conventions/agent.md § Agent Runtime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from typing import Any

import structlog
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langgraph.config import get_config

from app.agent.enforcement.call_check import (
    Delegation,
    PlannedCall,
    batch_calls,
    check_context_for_state,
    check_in_waves,
    deny_batch,
    plan_calls,
)
from app.agent.enforcement.denials import (
    denial_message,
    ends_denial_run,
    mark_passed,
)
from app.agent.enforcement.origin import read_origin
from app.agent.enforcement.policy import SecurityRuntime
from app.agent.enforcement.sources import tool_origins
from app.agent.enforcement.tool_content import (
    GUARD_REDACTED_KEY,
    map_text_blocks,
    message_text,
    without_unchecked_part,
)
from app.agent.security.detectors.unicode import (
    invisible_codepoints,
    sanitize_invisible_chars,
)
from app.agent.security.types import (
    CheckedCall,
    Checkpoint,
    Decision,
    GuardResult,
    SignalContext,
)

logger = structlog.get_logger()

# ``agent.guard.degraded`` reasons of the tools node.
HISTORY_UNREADABLE = "history_unreadable"
UNSUPPORTED_TOOLS_OUTPUT = "unsupported_tools_output"


class ToolCallsUnreadableError(RuntimeError):
    """The tools node cannot tell which calls it is to run; nothing is run."""

    def __init__(self, state_type: str) -> None:
        super().__init__(f"tool calls cannot be read from a {state_type} state")
        self.state_type = state_type


_TOOL_ERROR_MESSAGE = (
    "Tool execution failed; the requested operation could not be completed. "
    "Please try a different approach or rephrasing the request."
)


def handle_tool_error(exc: Exception) -> str:
    """Callable handler for ToolNode(handle_tool_errors=...).

    Logs the exception with exc_info so operators have full context, then
    returns a safe, non-leaking message that goes into ToolMessage(status="error").
    The message is seen only by the agent (LLM), not by the end user.
    """
    logger.error(
        "tool execution failed",
        error_type=type(exc).__name__,
        exc_info=exc,
    )
    return _TOOL_ERROR_MESSAGE


def _state_messages(state: Any) -> list[Any] | None:
    """Read the conversation out of a graph state; ``None`` when it has none.

    Both graphs run on ``MessagesState`` (a dict), but a state schema may
    also be a Pydantic model or a dataclass — hence the attribute fallback.
    ``None`` means "this shape has no readable ``messages``" and is a signal
    for the caller to degrade observably, not a licence to skip the check.
    """
    messages = (
        state.get("messages")
        if isinstance(state, dict)
        else getattr(state, "messages", None)
    )
    if isinstance(messages, Sequence) and not isinstance(messages, str | bytes):
        return list(messages)
    return None


def _clean_invisible_chars(message: ToolMessage) -> ToolMessage:
    """Drop invisible characters from every text block of a tool result.

    The cleanup applies to every tool alike: an invisible character is
    ordinary in program output and extracted text, and an instruction hidden
    in such characters is gone once they are. The list of blocks stays a list.
    """
    codepoints = invisible_codepoints(message_text(message))
    if not codepoints:
        return message
    logger.info(
        "tool_result invisible chars sanitized",
        tool=message.name,
        codepoints=codepoints[:20],
    )
    return message.model_copy(
        update={"content": map_text_blocks(message.content, sanitize_invisible_chars)}
    )


async def guard_tool_result(
    message: ToolMessage,
    *,
    security: SecurityRuntime,
    tool: BaseTool | None,
    in_subagent: bool = False,
) -> ToolMessage:
    """Clean one tool result, check it, and return it or its redacted stub.

    One result, one check — the unit is a single tool call, so a result can
    neither be skipped (there is no batch to fall out of) nor judged twice.
    The cleanup runs first, so the check judges the text the model will see.
    Results of an internal organization server are cleaned but not checked.
    The teacher's history is not part of this check: the question here is
    whether the text addresses the agent, not what was asked. A result too
    long to check whole comes back without the part the check did not read.
    """
    policy = security.policy
    if policy.invisible_chars_cleanup:
        message = _clean_invisible_chars(message)

    origin = read_origin(tool)
    if not policy.checks_result(origin):
        return message

    name = message.name or ""
    signal_context = SignalContext(
        call=CheckedCall(
            tool=name,
            origin=origin,
            trust=policy.trust_of(name, origin),
            tool_call_id=message.tool_call_id,
            in_subagent=in_subagent,
        )
    )
    result = await security.guard.check(
        message_text(message),
        Checkpoint.TOOL_RESULT,
        history=None,
        signal_context=signal_context,
    )
    if result.decision != Decision.BLOCK:
        note = security.messages.unchecked_result_part
        return without_unchecked_part(message, result.unchecked_span, note)

    logger.warning(
        "tool_result injection blocked",
        decided_by=result.decided_by,
        tool=message.name,
    )
    # The redacted message *replaces* the raw one rather than being appended
    # next to it — the poisoned text never enters the state at all. ``id`` is
    # carried over as-is: the message has not passed through ``add_messages``
    # yet, so it may still be unset, and the replacement must not invent one.
    # ``guard_redacted`` keeps the stub out of the sources of the call signals.
    return ToolMessage(
        id=message.id,
        tool_call_id=message.tool_call_id,
        name=message.name,
        content=security.messages.redacted_tool_result,
        status=message.status,
        additional_kwargs={**message.additional_kwargs, GUARD_REDACTED_KEY: True},
    )


def _split_per_call(state: Any, history: list[Any]) -> list[Any] | None:
    """Split a multi-call batch into one node input per tool call.

    Mirrors ``ToolNode._parse_input``: the calls it would execute are those of
    the *last* ``AIMessage``, so that is the message replaced — by a copy
    carrying a single call — in an otherwise untouched state, keeping whatever
    a tool reads off it (``ToolRuntime.state``) the same as in a batch run.

    ``None`` means "not splittable, run the node once": a state that is not a
    mapping (nothing to rebuild), a conversation that cannot be read, or a
    batch of one — where a split would be a copy of the original.
    """
    if not isinstance(state, dict) or not history:
        return None
    anchor_index = -1
    for i, message in enumerate(history):
        if isinstance(message, AIMessage):
            anchor_index = i
    if anchor_index == -1:
        return None
    anchor = history[anchor_index]
    calls = list(getattr(anchor, "tool_calls", None) or [])
    if len(calls) < 2:
        return None
    return [
        {
            **state,
            "messages": [
                *history[:anchor_index],
                anchor.model_copy(update={"tool_calls": [call]}),
                *history[anchor_index + 1 :],
            ],
        }
        for call in calls
    ]


def _merge_outputs(outputs: list[Any]) -> Any:
    """Recombine per-call node outputs into one node return value.

    Ordinary case — every call answered with a messages dict: one dict, the
    results in the order the model asked for them (not the order they
    finished), so the conversation written to the checkpoint reads the same as
    it did when the whole batch ran at once. The other case exists only
    because ``ToolNode`` answers with a list once a tool returns a ``Command``:
    those outputs are passed through side by side, the shape LangGraph already
    accepts from a node.
    """
    if all(isinstance(output, dict) for output in outputs):
        merged: dict[str, Any] = {}
        for output in outputs:
            merged.update({k: v for k, v in output.items() if k != "messages"})
        merged["messages"] = [
            m for output in outputs for m in output.get("messages", [])
        ]
        return merged
    flattened: list[Any] = []
    for output in outputs:
        if isinstance(output, list):
            flattened.extend(output)
        else:
            flattened.append(output)
    return flattened


async def _run_and_check(
    tool_node: Runnable[Any, Any],
    node_input: Any,
    config: Any,
    *,
    security: SecurityRuntime,
    tools_by_name: Mapping[str, BaseTool],
    on_result: Callable[[ToolMessage], None] | None,
    in_subagent: bool,
    passed: bool = False,
) -> Any:
    """Run the tools node over one input and check+report each result it yields.

    ``passed`` — the call went through the call check and its pass ends a
    run of denials: its result is marked so.
    """
    result = await tool_node.ainvoke(node_input, config)

    messages = result.get("messages") if isinstance(result, dict) else None
    if not isinstance(messages, list):
        # Unrecognised node output: ``ToolNode`` answers with a *list*
        # (``Command``s, plus one dict per plain result) as soon as a single
        # tool returns a ``Command``, and there is no ``ToolMessage`` batch in
        # that shape to hand the guard. No tool in this codebase returns a
        # ``Command`` today, so the branch is latent — but it is precisely the
        # branch on which results would reach the wire and the checkpoint
        # unchecked, so it degrades *loudly* instead of opening in silence
        # (conventions.md § «Восстановление: fail-safe vs fail-secure» —
        # деградация guard всегда наблюдаема).
        security.guard.report_degraded(
            Checkpoint.TOOL_RESULT,
            reason=UNSUPPORTED_TOOLS_OUTPUT,
            decision=Decision.PASS,
        )
        return result

    checked: list[Any] = []
    for message in messages:
        if not isinstance(message, ToolMessage):
            checked.append(message)
            continue
        message = await guard_tool_result(
            message,
            security=security,
            tool=tools_by_name.get(message.name or ""),
            in_subagent=in_subagent,
        )
        if passed:
            message = mark_passed(message)
        checked.append(message)
        if on_result is not None:
            # Reported only here, after the check and before this coroutine
            # returns: what goes on the wire is what the guard cleared, and it
            # goes there the moment *this* call is done, not when its
            # neighbours are.
            on_result(message)

    return {**result, "messages": checked}


async def _gather_all(tasks: Sequence[asyncio.Task[Any]]) -> list[Any]:
    """Await every task, then re-raise the first failure.

    A failing call cannot leave its siblings running unawaited past this node,
    and its error propagates as it would out of a single ``ToolNode`` run.
    """
    outputs = await asyncio.gather(*tasks, return_exceptions=True)
    for output in outputs:
        if isinstance(output, BaseException):
            raise output
    return list(outputs)


async def execute_tools_guarded(
    tool_node: Runnable[Any, Any],
    state: Any,
    *,
    security: SecurityRuntime,
    tools_by_name: Mapping[str, BaseTool],
    on_result: Callable[[ToolMessage], None] | None = None,
    in_subagent: bool = False,
    delegation: Delegation | None = None,
) -> Any:
    """Check each call, run it, check and report its result — per tool call.

    *Calls are checked before they run.* A call routed by
    ``ToolPolicy.route_call`` goes to ``SecurityGuard.check`` in waves
    (``enforcement.call_check``): a passed call starts running at once, a
    refused one is answered with a ``ToolMessage(status="error")`` that goes
    to ``on_result`` and into the output like any result; unrouted calls run
    straight away. A multi-call batch that cannot be split while one of its
    calls needs a check is refused whole.

    *The TOOL_RESULT check lives inside the tools node*, not on re-entry into
    the calling node, because the node's own output is what reaches the wire
    and the checkpoint: a check one super-step later would run *after* the
    poisoned text had been shown to the user.

    *Each call is its own unit of work.* ``ToolNode`` answers when the slowest
    call of a batch finishes, so a batch-shaped node would report a ten-second
    search as running until a three-minute subagent next to it is done. A
    multi-call batch is split into one node input per call
    (``_split_per_call``), the calls run concurrently, and each result is
    checked and handed to ``on_result`` the moment its own call is done. The
    price — one classifier call per result instead of one per batch — was
    weighed and accepted: do not "optimise" it back into a batch.

    ``tools_by_name`` is the node's tool set: a call and a result are matched
    to their tool by name, and the tool's origin stamp decides the checks.
    ``delegation`` — what a subagent's call check reads from outside: the main
    thread's teacher's words, the task and its documents; the main graph
    leaves it ``None`` and the teacher's words are joined from the state.
    ``on_result`` receives one final ``ToolMessage`` at a time — the hook both
    graphs report ``tool_result`` through; the subagent's tool proxy cannot,
    as its text has passed neither the guard nor ``ToolNode``'s sanitizer.

    Nothing degrades in silence: a state whose calls cannot be read ends the
    turn with an error after ``agent.guard.degraded``, and a node output with
    no ``ToolMessage`` batch is reported the same way.
    """
    config = get_config()
    history = _state_messages(state)
    calls = batch_calls(history) if history is not None else None
    if history is None or calls is None:
        security.guard.report_degraded(
            Checkpoint.TOOL_CALL_ARG,
            reason=HISTORY_UNREADABLE,
            decision=Decision.BLOCK,
        )
        raise ToolCallsUnreadableError(type(state).__name__)

    origins = tool_origins(tools_by_name)
    planned = plan_calls(
        calls,
        policy=security.policy,
        tools_by_name=tools_by_name,
        origins=origins,
        in_subagent=in_subagent,
    )
    run = partial(
        _run_and_check,
        tool_node,
        config=config,
        security=security,
        tools_by_name=tools_by_name,
        on_result=on_result,
        in_subagent=in_subagent,
    )

    per_call_inputs = _split_per_call(state, history)
    if per_call_inputs is None and len(planned) == 1:
        per_call_inputs = [state]
    if all(call.route is None for call in planned):
        if per_call_inputs is None:
            return await run(state)
        return _merge_outputs(
            await _gather_all(
                [asyncio.create_task(run(node_input)) for node_input in per_call_inputs]
            )
        )

    context = check_context_for_state(
        history,
        state,
        delegation=delegation,
        policy=security.policy,
        origins=origins,
    )
    if per_call_inputs is None:
        denied = await deny_batch(planned, security=security, context=context)
        for denial in denied:
            if on_result is not None:
                on_result(denial)
        return {"messages": denied}

    tasks: dict[int, asyncio.Task[Any]] = {
        call.index: asyncio.create_task(run(per_call_inputs[call.index]))
        for call in planned
        if call.route is None
    }
    denials: dict[int, Any] = {}

    def on_decided(call: PlannedCall, result: GuardResult) -> None:
        if result.decision == Decision.PASS:
            tasks[call.index] = asyncio.create_task(
                run(per_call_inputs[call.index], passed=ends_denial_run(result))
            )
            return
        denial = denial_message(call.tool_call, result, security.messages)
        if on_result is not None:
            on_result(denial)
        denials[call.index] = {"messages": [denial]}

    try:
        await check_in_waves(
            planned,
            guard=security.guard,
            context=context,
            limit=security.policy.denial_limit,
            on_decided=on_decided,
        )
    except BaseException:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        raise

    order = sorted(tasks)
    executed = dict(
        zip(order, await _gather_all([tasks[i] for i in order]), strict=True)
    )
    return _merge_outputs(
        [
            executed[call.index] if call.index in executed else denials[call.index]
            for call in planned
        ]
    )
