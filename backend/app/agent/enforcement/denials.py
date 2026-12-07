"""Refused tool calls: the refusal message, the denial count and the waves.

A refused call answers the agent like any tool result: a ``ToolMessage``
with ``status="error"`` and a fixed text around the reason. Marks in
``additional_kwargs`` carry what the tools node needs on the next step:

* ``guard_denied`` and ``decided_by`` — on a refusal;
* ``guard_passed`` — on the result of a call that was checked and whose pass
  ends a run of denials.

The count of consecutive denials reads these marks over the current turn:
a refusal adds one, a marked pass ends the run, a result without marks
changes nothing. Not every pass is marked (:func:`ends_denial_run`): a call
let through by a cheap signal alone ("seen address") costs nothing and says
nothing about the calls refused around it — its result stays unmarked, like
that of a tool that is not checked, or a refused call could be retried
without end between free page reads. The guard decides the limit from the
count; this module only counts.

Within one batch the checked calls go in waves: a wave is as large as what
is left to the limit, its calls are checked together, and their decisions
update the count in the model's order. A batch cannot outrun the limit, and
a batch of two or three calls is checked without waiting.

Everything here is pure: no I/O, no guard calls.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from langchain_core.messages import BaseMessage, HumanMessage, ToolCall, ToolMessage

from app.agent.security.detectors.urls import URL_PATTERN
from app.agent.security.types import (
    DECIDED_BY_CLASSIFIER,
    DECIDED_BY_CLASSIFIER_OFF,
    DECIDED_BY_DENIAL_LIMIT,
    DECIDED_BY_FAIL_MODE,
    Decision,
    GuardResult,
    SecurityMessages,
)

GUARD_DENIED_KEY = "guard_denied"
GUARD_PASSED_KEY = "guard_passed"
DECIDED_BY_KEY = "decided_by"

# Passes that end a run of denials: the classifier's, and those of a check
# that had no classifier to ask or did not happen. A pass decided any other
# way — by a cheap signal — does not end a run until it is listed here.
_RUN_ENDING_PASSES = frozenset(
    {DECIDED_BY_CLASSIFIER, DECIDED_BY_CLASSIFIER_OFF, DECIDED_BY_FAIL_MODE}
)

REASON_MAX_CHARS = 300
_REASON_SLOT = "{reason}"
_REASON_TRAILING = " .;,"


def clean_reason(reason: str) -> str:
    """The classifier's reason made fit for the agent to read.

    Addresses are cut out — a refusal must not become a source of an
    address — the text goes on one line, is capped at ``REASON_MAX_CHARS``,
    loses the trailing period the template adds itself, and its angle
    brackets are escaped so it cannot open or close a tag.
    """
    text = " ".join(URL_PATTERN.sub(" ", reason).split())
    text = text[:REASON_MAX_CHARS].rstrip(_REASON_TRAILING)
    return text.replace("<", "&lt;").replace(">", "&gt;")


def denial_text(result: GuardResult, messages: SecurityMessages) -> str:
    """The text the agent reads in place of a refused call's result.

    A check that did not happen says so; the denial limit has its own text;
    every other refusal puts the cleaned reason into ``denied_call``, or
    ``unspecified_reason`` when nothing of the reason survives the cleaning.
    """
    if result.decided_by == DECIDED_BY_FAIL_MODE:
        return messages.check_unavailable
    if result.decided_by == DECIDED_BY_DENIAL_LIMIT:
        return messages.denial_limit
    reason = clean_reason(result.reason) or messages.unspecified_reason
    return messages.denied_call.replace(_REASON_SLOT, reason)


def denial_message(
    tool_call: ToolCall, result: GuardResult, messages: SecurityMessages
) -> ToolMessage:
    """The refusal of one call, shaped as the result the call would have had."""
    return ToolMessage(
        content=denial_text(result, messages),
        name=tool_call["name"],
        tool_call_id=tool_call.get("id") or "",
        status="error",
        additional_kwargs={GUARD_DENIED_KEY: True, DECIDED_BY_KEY: result.decided_by},
    )


def mark_passed(message: ToolMessage) -> ToolMessage:
    """The result of a checked call that passed, marked so it ends a denial run."""
    return message.model_copy(
        update={
            "additional_kwargs": {**message.additional_kwargs, GUARD_PASSED_KEY: True}
        }
    )


def ends_denial_run(result: GuardResult) -> bool:
    """Whether a decision ends a run of denials: a pass that was not free."""
    return result.decision == Decision.PASS and result.decided_by in _RUN_ENDING_PASSES


def is_denial(message: BaseMessage) -> bool:
    return isinstance(message, ToolMessage) and bool(
        message.additional_kwargs.get(GUARD_DENIED_KEY)
    )


def count_consecutive_denials(messages: Sequence[BaseMessage]) -> int:
    """Denials in a row at the end of the current turn.

    The turn starts after the last ``HumanMessage``. Walking back from the
    end, a refusal adds one, a marked pass ends the run, and a result without
    marks — a tool that is not checked, a free pass — is skipped.
    """
    count = 0
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            break
        if not isinstance(message, ToolMessage):
            continue
        if message.additional_kwargs.get(GUARD_PASSED_KEY):
            break
        if message.additional_kwargs.get(GUARD_DENIED_KEY):
            count += 1
    return count


def next_wave[T](
    pending: Sequence[T], consecutive_denials: int, limit: int | None
) -> tuple[list[T], list[T]]:
    """Split the checked calls still waiting into the next wave and the rest.

    The wave is as large as what is left to the limit. Once the limit is
    reached, the rest goes in one wave: the guard refuses each without the
    classifier. Without a limit the whole batch is one wave.
    """
    if limit is None or consecutive_denials >= limit:
        return list(pending), []
    size = limit - consecutive_denials
    return list(pending[:size]), list(pending[size:])


def advance_denials(consecutive_denials: int, decisions: Iterable[Decision]) -> int:
    """The count after a wave: in order, a pass resets it, a refusal adds one."""
    count = consecutive_denials
    for decision in decisions:
        count = count + 1 if decision == Decision.BLOCK else 0
    return count


def counted_decisions(results: Iterable[GuardResult]) -> list[Decision]:
    """The decisions of a wave that move the count: refusals and run-ending passes."""
    return [
        result.decision
        for result in results
        if result.decision == Decision.BLOCK or ends_denial_run(result)
    ]


__all__ = [
    "DECIDED_BY_KEY",
    "GUARD_DENIED_KEY",
    "GUARD_PASSED_KEY",
    "REASON_MAX_CHARS",
    "advance_denials",
    "clean_reason",
    "count_consecutive_denials",
    "counted_decisions",
    "denial_message",
    "denial_text",
    "ends_denial_run",
    "is_denial",
    "mark_passed",
    "next_wave",
]
