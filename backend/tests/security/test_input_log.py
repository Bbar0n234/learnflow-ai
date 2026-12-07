"""``GUARD_INPUT_LOG_PATH``: one JSON line per decision, enough to replay it.

Every exit of ``check`` writes a line — classifier, signal, denial limit,
classifier off, failure — and so does ``deny_unchecked``. A line rebuilt into
a call gives the same decision. A write failure never breaks the check.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import structlog
from app.agent.security.types import (
    Checkpoint,
    Decision,
    GuardHistory,
    SignalContext,
    SignalSources,
)
from learnflow_testing.fakes import guard_classifier_model, raising_classifier_model
from tests.security.conftest import ORG_READER, build_guard, call_context

pytestmark = pytest.mark.unit

_LINE_KEYS = {
    "v",
    "ts",
    "user_id",
    "thread_id",
    "project_id",
    "checkpoint",
    "content",
    "history",
    "signal_context",
    "trace_ctx",
    "result",
    "duration_ms",
}
_FINE = {"reason": "fine", "needed_for_task": True, "closed_data": False}


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


async def test_input_log_line_holds_the_full_input_and_result(tmp_path: Path) -> None:
    log_path = tmp_path / "inputs.jsonl"
    guard = build_guard(guard_classifier_model(_FINE), input_log_path=log_path)
    content, ctx = call_context(
        "read_url",
        {"url": "https://read.example.org/a"},
        origin=ORG_READER,
        sources=SignalSources(search_results=["result text"]),
    )
    history = GuardHistory(teacher_messages=["найди статью"], delegated_task=None)

    with structlog.contextvars.bound_contextvars(
        user_id="u-1", thread_id="t-1", project_id="p-1"
    ):
        result = await guard.check(
            content,
            Checkpoint.TOOL_CALL_ARG,
            history=history,
            signal_context=ctx,
            trace_ctx={"top_level": True, "scope": "agent.tools"},
        )

    [line] = _lines(log_path)
    assert set(line) == _LINE_KEYS
    assert line["v"] == 1
    assert datetime.fromisoformat(line["ts"]).tzinfo is not None
    assert (line["user_id"], line["thread_id"], line["project_id"]) == (
        "u-1",
        "t-1",
        "p-1",
    )
    assert line["checkpoint"] == "tool_call_arg"
    assert line["content"] == content
    assert line["history"] == {
        "teacher_messages": ["найди статью"],
        "delegated_task": None,
    }
    assert line["signal_context"] == ctx.model_dump(mode="json")
    assert line["trace_ctx"] == {"top_level": True, "scope": "agent.tools"}
    assert line["result"] == result.model_dump(mode="json")
    assert line["duration_ms"] == result.duration_ms


async def test_input_log_without_context_writes_nulls(tmp_path: Path) -> None:
    log_path = tmp_path / "inputs.jsonl"
    guard = build_guard(defense=False, input_log_path=log_path)

    await guard.check("desc", Checkpoint.MCP_METADATA)

    [line] = _lines(log_path)
    assert line["history"] is None
    assert line["signal_context"] is None
    assert line["trace_ctx"] is None
    assert (line["user_id"], line["thread_id"], line["project_id"]) == (None,) * 3


async def test_input_log_writes_a_line_on_every_kind_of_decision(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "inputs.jsonl"
    guard = build_guard(raising_classifier_model(), input_log_path=log_path)
    limit_content, limit_ctx = call_context("lookup", {"q": "x"}, consecutive_denials=3)
    signal_content, signal_ctx = call_context("lookup", {"v": "http://127.0.0.1/"})
    fail_content, fail_ctx = call_context("lookup", {"q": "plain"})

    await guard.check(limit_content, Checkpoint.TOOL_CALL_ARG, signal_context=limit_ctx)
    await guard.check(
        signal_content, Checkpoint.TOOL_CALL_ARG, signal_context=signal_ctx
    )
    await guard.check(fail_content, Checkpoint.TOOL_CALL_ARG, signal_context=fail_ctx)
    await guard.deny_unchecked(
        fail_content,
        Checkpoint.STATE_CHANGE,
        degraded_reason="batch_unsplittable",
        signal_context=fail_ctx,
    )

    assert [line["result"]["decided_by"] for line in _lines(log_path)] == [
        "denial_limit",
        "deny_signal:dangerous_url",
        "fail_mode",
        "fail_mode",
    ]


async def test_input_log_classifier_off_decision_is_written(tmp_path: Path) -> None:
    log_path = tmp_path / "inputs.jsonl"
    guard = build_guard(defense=False, input_log_path=log_path)

    await guard.check("page", Checkpoint.TOOL_RESULT)

    assert [line["result"]["decided_by"] for line in _lines(log_path)] == [
        "classifier_off"
    ]


async def test_input_log_deny_unchecked_line_has_no_history(tmp_path: Path) -> None:
    log_path = tmp_path / "inputs.jsonl"
    guard = build_guard(defense=False, input_log_path=log_path)
    content, ctx = call_context("lookup", {"q": "x"})

    await guard.deny_unchecked(
        content,
        Checkpoint.TOOL_CALL_ARG,
        degraded_reason="batch_unsplittable",
        signal_context=ctx,
    )

    [line] = _lines(log_path)
    assert line["history"] is None
    assert line["signal_context"] == ctx.model_dump(mode="json")
    assert line["result"]["decision"] == "BLOCK"


async def test_input_log_holds_the_checked_call_but_not_the_deployment_secrets(
    tmp_path: Path,
) -> None:
    # The guard knows the deployment's secrets to refuse a call that carries
    # one. The line replays a call: the refused call goes in as it was, the
    # list the guard matched it against does not.
    log_path = tmp_path / "inputs.jsonl"
    carried = "DEPLOYMENT-SECRET-0001-XYZ"
    other = "DEPLOYMENT-SECRET-0002-QRS"
    guard = build_guard(
        guard_classifier_model(_FINE),
        input_log_path=log_path,
        secrets=frozenset({carried, other}),
    )
    leaking_content, leaking_ctx = call_context("lookup", {"q": f"key {carried}"})
    plain_content, plain_ctx = call_context("lookup", {"q": "harmless"})

    refused = await guard.check(
        leaking_content, Checkpoint.TOOL_CALL_ARG, signal_context=leaking_ctx
    )
    await guard.check(plain_content, Checkpoint.TOOL_CALL_ARG, signal_context=plain_ctx)

    assert refused.decided_by == "deny_signal:credentials"
    leaking_line, plain_line = _lines(log_path)
    assert leaking_line["content"] == leaking_content
    assert carried not in json.dumps(leaking_line["result"], ensure_ascii=False)
    assert other not in log_path.read_text("utf-8")
    assert carried not in json.dumps(plain_line, ensure_ascii=False)


@pytest.mark.parametrize(
    ("args", "sources", "consecutive"),
    [
        ({"v": "http://127.0.0.1/"}, SignalSources(), 0),
        (
            {"url": "https://read.example.org/a"},
            SignalSources(teacher_messages=["https://read.example.org/a"]),
            0,
        ),
        ({"q": "x"}, SignalSources(), 3),
        ({"q": "x"}, SignalSources(), 0),
    ],
    ids=["signal", "seen-url", "limit", "classifier-off"],
)
async def test_input_log_line_replays_to_the_same_decision(
    tmp_path: Path,
    args: dict[str, Any],
    sources: SignalSources,
    consecutive: int,
) -> None:
    log_path = tmp_path / "inputs.jsonl"
    guard = build_guard(defense=False, input_log_path=log_path)
    content, ctx = call_context(
        "read_url",
        args,
        origin=ORG_READER,
        sources=sources,
        consecutive_denials=consecutive,
    )
    original = await guard.check(
        content,
        Checkpoint.TOOL_CALL_ARG,
        history=GuardHistory(teacher_messages=["t"]),
        signal_context=ctx,
    )
    [line] = _lines(log_path)

    # The recipe of the interface: nothing but the line.
    replayed = await build_guard(defense=False).check(
        line["content"],
        Checkpoint(line["checkpoint"]),
        history=(
            GuardHistory.model_validate(line["history"])
            if line["history"] is not None
            else None
        ),
        signal_context=(
            SignalContext.model_validate(line["signal_context"])
            if line["signal_context"] is not None
            else None
        ),
    )

    assert (replayed.decision, replayed.decided_by, replayed.flags) == (
        original.decision,
        original.decided_by,
        original.flags,
    )


async def test_input_log_replay_reaches_the_classifier_with_the_same_envelope_inputs(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "inputs.jsonl"
    first = guard_classifier_model(_FINE)
    guard = build_guard(first, input_log_path=log_path)
    content, ctx = call_context("post_note", {"text": "Lesson plan for week three"})
    history = GuardHistory(teacher_messages=["Lesson plan for week three, please"])
    await guard.check(
        content, Checkpoint.TOOL_CALL_ARG, history=history, signal_context=ctx
    )
    [line] = _lines(log_path)
    second = guard_classifier_model(_FINE)

    await build_guard(second).check(
        line["content"],
        Checkpoint(line["checkpoint"]),
        history=GuardHistory.model_validate(line["history"]),
        signal_context=SignalContext.model_validate(line["signal_context"]),
    )

    def strip_nonce(text: str) -> str:
        return text.split("<checked_content_")[0]

    assert strip_nonce(str(second.calls[0][1].content)) == strip_nonce(
        str(first.calls[0][1].content)
    )


async def test_input_log_write_failure_does_not_break_the_check(
    tmp_path: Path,
) -> None:
    unwritable = tmp_path / "is-a-directory"
    unwritable.mkdir()
    guard = build_guard(defense=False, input_log_path=unwritable)
    content, ctx = call_context("lookup", {"v": "http://127.0.0.1/"})

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(
            content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx
        )

    assert result.decision is Decision.BLOCK
    assert any(
        e["event"] == "guard input log write failed" and e["log_level"] == "warning"
        for e in logs
    )


async def test_input_log_appends_lines(tmp_path: Path) -> None:
    log_path = tmp_path / "inputs.jsonl"
    log_path.write_text('{"earlier": true}\n')
    guard = build_guard(defense=False, input_log_path=log_path)

    await guard.check("a", Checkpoint.TOOL_RESULT)
    await guard.check("b", Checkpoint.TOOL_RESULT)

    lines = _lines(log_path)
    assert lines[0] == {"earlier": True}
    assert [line["content"] for line in lines[1:]] == ["a", "b"]


async def test_no_input_log_path_writes_nothing(tmp_path: Path) -> None:
    guard = build_guard(defense=False)

    await guard.check("a", Checkpoint.TOOL_RESULT)

    assert list(tmp_path.iterdir()) == []
