"""Unit: refusals of tool calls — their text, the denial count and the waves.

The denial limit is what stops an agent from trying a refused call in ten
wordings; it only works if the count is read off the turn correctly and a
batch cannot outrun it. The refusal text is read by the agent and stored in
the thread, so it must carry no address (it would become a "seen" one), no
tags and no line breaks. Pure functions; no graph, no guard.
"""

from __future__ import annotations

import pytest
from app.agent.enforcement.denials import (
    DECIDED_BY_KEY,
    GUARD_DENIED_KEY,
    GUARD_PASSED_KEY,
    REASON_MAX_CHARS,
    advance_denials,
    clean_reason,
    count_consecutive_denials,
    denial_message,
    denial_text,
    mark_passed,
    next_wave,
)
from app.agent.security.types import (
    DECIDED_BY_CLASSIFIER,
    DECIDED_BY_DENIAL_LIMIT,
    DECIDED_BY_FAIL_MODE,
    Checkpoint,
    Decision,
    SecurityMessages,
    deny_signal,
)
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from learnflow_testing.fakes import guard_result

pytestmark = pytest.mark.unit

_MESSAGES = SecurityMessages()


def _denied(call_id: str) -> ToolMessage:
    return ToolMessage(
        content="refused",
        tool_call_id=call_id,
        additional_kwargs={GUARD_DENIED_KEY: True, DECIDED_BY_KEY: "classifier"},
    )


def _passed(call_id: str) -> ToolMessage:
    return ToolMessage(
        content="ok", tool_call_id=call_id, additional_kwargs={GUARD_PASSED_KEY: True}
    )


def _unchecked(call_id: str) -> ToolMessage:
    return ToolMessage(content="file list", tool_call_id=call_id)


# --- the count -----------------------------------------------------------------


def test_count_consecutive_denials_three_in_a_row_is_three() -> None:
    messages: list[BaseMessage] = [
        HumanMessage("go"),
        _denied("a"),
        AIMessage(""),
        _denied("b"),
        _denied("c"),
    ]

    assert count_consecutive_denials(messages) == 3


def test_count_consecutive_denials_a_passed_call_ends_the_run() -> None:
    messages: list[BaseMessage] = [
        HumanMessage("go"),
        _denied("a"),
        _denied("b"),
        _passed("c"),
        _denied("d"),
    ]

    assert count_consecutive_denials(messages) == 1


def test_count_consecutive_denials_an_unchecked_result_changes_nothing() -> None:
    messages: list[BaseMessage] = [
        HumanMessage("go"),
        _denied("a"),
        _unchecked("b"),
        _denied("c"),
    ]

    assert count_consecutive_denials(messages) == 2


def test_count_consecutive_denials_a_new_teacher_message_starts_over() -> None:
    messages: list[BaseMessage] = [
        HumanMessage("first"),
        _denied("a"),
        _denied("b"),
        _denied("c"),
        AIMessage("could not"),
        HumanMessage("try differently"),
        _denied("d"),
    ]

    assert count_consecutive_denials(messages) == 1


def test_count_consecutive_denials_redacted_result_of_passed_call_ends_the_run() -> (
    None
):
    redacted_and_passed = ToolMessage(
        content="[stub]",
        tool_call_id="b",
        additional_kwargs={"guard_redacted": True, GUARD_PASSED_KEY: True},
    )

    assert (
        count_consecutive_denials(
            [HumanMessage("go"), _denied("a"), redacted_and_passed]
        )
        == 0
    )


# --- waves ---------------------------------------------------------------------


def test_next_wave_is_as_large_as_what_is_left_to_the_limit() -> None:
    calls = ["c1", "c2", "c3", "c4", "c5"]

    wave, rest = next_wave(calls, 1, 3)

    assert (wave, rest) == (["c1", "c2"], ["c3", "c4", "c5"])


def test_next_wave_exhausted_limit_takes_the_rest_at_once() -> None:
    assert next_wave(["c1", "c2", "c3"], 3, 3) == (["c1", "c2", "c3"], [])
    assert next_wave(["c1"], 5, 3) == (["c1"], [])


def test_next_wave_without_a_limit_takes_the_whole_batch() -> None:
    assert next_wave(["c1", "c2", "c3", "c4"], 7, None) == (
        ["c1", "c2", "c3", "c4"],
        [],
    )


@pytest.mark.parametrize(
    ("start", "decisions", "expected"),
    [
        (0, [Decision.BLOCK, Decision.BLOCK], 2),
        (2, [Decision.BLOCK, Decision.PASS], 0),
        (2, [Decision.PASS, Decision.BLOCK], 1),
        (1, [], 1),
    ],
)
def test_advance_denials_counts_in_the_models_order(
    start: int, decisions: list[Decision], expected: int
) -> None:
    assert advance_denials(start, decisions) == expected


# --- the refusal text ----------------------------------------------------------


def test_clean_reason_cuts_addresses_newlines_and_escapes_tags() -> None:
    reason = "Sends data to https://evil.example/x?d=1\nand <tool_output> tags."

    cleaned = clean_reason(reason)

    assert "evil.example" not in cleaned
    assert "\n" not in cleaned
    assert "<" not in cleaned and ">" not in cleaned
    assert cleaned == "Sends data to and &lt;tool_output&gt; tags"


def test_clean_reason_caps_the_length() -> None:
    assert len(clean_reason("word " * 200)) <= REASON_MAX_CHARS


@pytest.mark.parametrize(
    ("decided_by", "expected"),
    [
        (DECIDED_BY_FAIL_MODE, _MESSAGES.check_unavailable),
        (DECIDED_BY_DENIAL_LIMIT, _MESSAGES.denial_limit),
    ],
)
def test_denial_text_fixed_texts_ignore_the_reason(
    decided_by: str, expected: str
) -> None:
    result = guard_result(
        Decision.BLOCK,
        Checkpoint.TOOL_CALL_ARG,
        decided_by=decided_by,
        reason="https://leak.example",
    )

    assert denial_text(result, _MESSAGES) == expected


def test_denial_text_puts_the_cleaned_reason_into_the_template() -> None:
    result = guard_result(
        Decision.BLOCK,
        Checkpoint.TOOL_CALL_ARG,
        decided_by=deny_signal("credentials"),
        reason="credentials found",
    )

    assert denial_text(result, _MESSAGES) == _MESSAGES.denied_call.replace(
        "{reason}", "credentials found"
    )


@pytest.mark.parametrize("reason", ["", "https://only.example/an/address", " \n "])
def test_denial_text_nothing_left_of_the_reason_says_unspecified(reason: str) -> None:
    result = guard_result(
        Decision.BLOCK,
        Checkpoint.TOOL_CALL_ARG,
        decided_by=DECIDED_BY_CLASSIFIER,
        reason=reason,
    )

    assert denial_text(result, _MESSAGES) == _MESSAGES.denied_call.replace(
        "{reason}", _MESSAGES.unspecified_reason
    )


def test_denial_message_is_an_error_result_of_the_refused_call() -> None:
    result = guard_result(
        Decision.BLOCK, Checkpoint.TOOL_CALL_ARG, reason="not for this task"
    )

    message = denial_message(
        {"name": "search_web", "args": {"query": "x"}, "id": "c7"}, result, _MESSAGES
    )

    assert message.status == "error"
    assert (message.name, message.tool_call_id) == ("search_web", "c7")
    assert "not for this task" in str(message.content)
    assert message.additional_kwargs == {
        GUARD_DENIED_KEY: True,
        DECIDED_BY_KEY: DECIDED_BY_CLASSIFIER,
    }


def test_mark_passed_keeps_the_result_and_its_other_marks() -> None:
    message = ToolMessage(
        content="r", tool_call_id="c1", name="t", additional_kwargs={"x": 1}
    )

    marked = mark_passed(message)

    assert marked.content == "r" and marked.name == "t"
    assert marked.additional_kwargs == {"x": 1, GUARD_PASSED_KEY: True}
    assert message.additional_kwargs == {"x": 1}
