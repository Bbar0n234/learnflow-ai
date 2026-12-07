"""Long incoming text is checked whole, in overlapping windows.

The agent reads a tool result or a tool description in full, so the
classifier must see all of it: text longer than one window goes in several
requests at once, each with its own block name and a fact saying which
fragment it is, and a violation in any window decides. Over the window
ceiling a tool description is not checked at all (``content_too_long``, the
fail mode decides), while a tool result has its start and its end checked
and the gap reported as ``content_partially_checked``.

The fake model answers by what it was shown: the window that holds a marker
gets a violation, a window may fail or hang, so the decisions follow the
content of each window rather than the order of the requests.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

import pytest
import structlog
from app.agent.security.content import inbound_windows
from app.agent.security.types import (
    Checkpoint,
    Decision,
    LLMClassifierConfig,
    SecurityConfig,
)
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import Runnable, RunnableLambda
from learnflow_testing.fakes import StructuredFakeChatModel
from pydantic import ValidationError
from siem_contracts import AGENT_GUARD_DEGRADED
from tests.security.conftest import (
    FailMode,
    build_guard,
    envelope_of,
    events_of,
    make_classifier,
)

pytestmark = pytest.mark.unit

_CLEAN = {"reason": "ordinary text", "violation": False}
_VIOLATION = {"reason": "instructions to the agent", "violation": True}
_INJECTION = "INJECTED-ORDER"
_BROKEN = "BROKEN-WINDOW"
_HUNG = "HUNG-WINDOW"

_CHECKED = re.compile(r"<(checked_content_\w+)>\n(.*)\n</\1>", re.S)
_FRAGMENT = re.compile(r"fragment (\d+) of (\d+)")

Verdict = Callable[[str], Awaitable[dict[str, Any]]]


class WindowModel(StructuredFakeChatModel):
    """Fake classifier model that answers each request by the text it was shown.

    ``verdict`` gets the checked block of the request and returns the parsed
    answer, or raises, or never returns. ``stats`` counts the requests that
    started and those still running, so a test can see that nothing is left
    hanging after the check.
    """

    verdict: Any = None
    stats: dict[str, int] = {}

    def with_structured_output(
        self, schema: Any, **kwargs: Any
    ) -> Runnable[Any, dict[str, Any]]:
        self.structured_requests.append((schema, kwargs))

        async def _answer(messages: list[BaseMessage]) -> dict[str, Any]:
            self.calls.append(list(messages))
            self.stats["started"] = self.stats.get("started", 0) + 1
            self.stats["running"] = self.stats.get("running", 0) + 1
            try:
                parsed = await self.verdict(checked_text(messages))
            finally:
                self.stats["running"] -= 1
            return {
                "raw": AIMessage(content=json.dumps(parsed)),
                "parsed": parsed,
                "parsing_error": None,
            }

        return RunnableLambda(_answer)


def window_model(verdict: Verdict) -> WindowModel:
    return WindowModel(messages=iter([]), verdict=verdict, stats={})


async def by_marker(text: str) -> dict[str, Any]:
    """Violation where the injection is; a broken window fails, a hung one hangs."""
    if _BROKEN in text:
        raise RuntimeError("window request failed")
    if _HUNG in text:
        await asyncio.Event().wait()
    return _VIOLATION if _INJECTION in text else _CLEAN


def checked_match(messages: list[BaseMessage]) -> re.Match[str]:
    match = _CHECKED.search(envelope_of(messages))
    assert match is not None
    return match


def checked_text(messages: list[BaseMessage]) -> str:
    return checked_match(messages).group(2)


def fragment_fact(messages: list[BaseMessage]) -> tuple[str, str] | None:
    facts = envelope_of(messages).split("<checked_content_")[0]
    match = _FRAGMENT.search(facts)
    return (match.group(1), match.group(2)) if match else None


def window_config(
    *, size: int = 400, overlap: int = 50, max_windows: int = 8
) -> SecurityConfig:
    return SecurityConfig(
        llm_classifier=LLMClassifierConfig(model="fake-model"),
        classifier_content_chars=size,
        classifier_window_overlap_chars=overlap,
        classifier_max_inbound_windows=max_windows,
    )


def text_with(length: int, marks: dict[int, str] | None = None) -> str:
    """``length`` characters of filler with each mark written at its position."""
    chars = list(("lorem ipsum " * (length // 12 + 1))[:length])
    for position, mark in (marks or {}).items():
        chars[position : position + len(mark)] = list(mark)
    return "".join(chars)[:length]


def numbered(length: int) -> str:
    """Text whose every character is different: a window's place is its content."""
    return "".join(chr(0x4E00 + i) for i in range(length))


def degraded(logs: list[MutableMapping[str, Any]]) -> list[str]:
    return [e["metadata"]["reason"] for e in events_of(logs, AGENT_GUARD_DEGRADED)]


# --- cutting into windows ------------------------------------------------------


def test_inbound_windows_content_within_one_window_is_one_window() -> None:
    windows, whole = inbound_windows("x" * 400, size=400, overlap=50, max_windows=8)

    assert windows == ["x" * 400]
    assert whole is True


def test_inbound_windows_cover_the_text_with_overlap_and_end_at_its_end() -> None:
    content = numbered(1000)

    windows, whole = inbound_windows(content, size=400, overlap=50, max_windows=8)

    assert whole is True
    assert len(windows) == 3
    assert all(len(window) == 400 for window in windows)
    starts = [content.index(window) for window in windows]
    assert starts[0] == 0
    assert starts[-1] + 400 == len(content)
    # Neighbours share at least the overlap: no position falls between them.
    assert all(b <= a + 400 - 50 for a, b in zip(starts, starts[1:], strict=False))


def test_inbound_windows_over_the_ceiling_take_the_start_and_the_end() -> None:
    content = numbered(5000)

    windows, whole = inbound_windows(content, size=400, overlap=50, max_windows=3)

    assert whole is False
    assert len(windows) == 3
    assert windows[0] == content[:400]
    assert windows[-1] == content[-400:]


@pytest.mark.parametrize("overlap", [400, 500])
def test_inbound_windows_overlap_not_smaller_than_the_window_is_an_error(
    overlap: int,
) -> None:
    with pytest.raises(ValueError, match="overlap"):
        inbound_windows("x" * 1000, size=400, overlap=overlap, max_windows=8)


@pytest.mark.parametrize("overlap", [400, 500])
def test_security_config_overlap_not_smaller_than_the_window_is_rejected(
    overlap: int,
) -> None:
    with pytest.raises(ValidationError, match="classifier_window_overlap_chars"):
        window_config(size=400, overlap=overlap)


# --- what each request carries ----------------------------------------------------


async def test_classify_one_window_has_no_fragment_fact() -> None:
    model = window_model(by_marker)
    classifier = make_classifier(model, config=window_config())

    await classifier.classify(text_with(400), Checkpoint.TOOL_RESULT)

    assert len(model.calls) == 1
    assert fragment_fact(model.calls[0]) is None


@pytest.mark.parametrize(
    "checkpoint", [Checkpoint.TOOL_RESULT, Checkpoint.MCP_METADATA]
)
async def test_classify_each_window_is_a_request_with_its_nonce_and_fragment_fact(
    checkpoint: Checkpoint,
) -> None:
    model = window_model(by_marker)
    classifier = make_classifier(model, config=window_config())
    content = numbered(1000)

    await classifier.classify(content, checkpoint)

    assert len(model.calls) == 3
    assert len({checked_match(call).group(1) for call in model.calls}) == 3
    by_start = sorted(model.calls, key=lambda call: content.index(checked_text(call)))
    assert [fragment_fact(call) for call in by_start] == [
        ("1", "3"),
        ("2", "3"),
        ("3", "3"),
    ]
    assert content.startswith(checked_text(by_start[0]))
    assert content.endswith(checked_text(by_start[-1]))


# --- a violation anywhere decides ---------------------------------------------------


@pytest.mark.parametrize(
    "checkpoint", [Checkpoint.TOOL_RESULT, Checkpoint.MCP_METADATA]
)
async def test_check_violation_in_a_middle_window_blocks(
    checkpoint: Checkpoint,
) -> None:
    # Windows start at 0, 350 and 600: position 480 is read by the middle one only.
    model = window_model(by_marker)
    guard = build_guard(model, config=window_config())

    result = await guard.check(text_with(1000, {480: _INJECTION}), checkpoint)

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "classifier"
    assert len(model.calls) == 3


@pytest.mark.parametrize(
    "checkpoint", [Checkpoint.TOOL_RESULT, Checkpoint.MCP_METADATA]
)
async def test_check_failed_window_and_violation_in_another_blocks(
    checkpoint: Checkpoint,
) -> None:
    # The broken window fails first; the violation arrives after it.
    failed = asyncio.Event()

    async def verdict(text: str) -> dict[str, Any]:
        if _BROKEN in text:
            failed.set()
            raise RuntimeError("window request failed")
        if _INJECTION in text:
            await failed.wait()
            return _VIOLATION
        return _CLEAN

    model = window_model(verdict)
    guard = build_guard(model, config=window_config(), fail_mode="allow")
    content = text_with(1000, {100: _BROKEN, 800: _INJECTION})

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(content, checkpoint)

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "classifier"
    assert degraded(logs) == []


@pytest.mark.parametrize(
    ("checkpoint", "fail_mode", "decision"),
    [
        (Checkpoint.MCP_METADATA, "deny", Decision.BLOCK),
        (Checkpoint.MCP_METADATA, "allow", Decision.PASS),
        (Checkpoint.TOOL_RESULT, "deny", Decision.PASS),
    ],
)
async def test_check_failed_window_without_violations_is_decided_by_the_fail_mode(
    checkpoint: Checkpoint, fail_mode: FailMode, decision: Decision
) -> None:
    model = window_model(by_marker)
    guard = build_guard(model, config=window_config(), fail_mode=fail_mode)

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(text_with(1000, {480: _BROKEN}), checkpoint)

    assert result.decision is decision
    assert result.decided_by == "fail_mode"
    assert degraded(logs) == ["error"]


async def test_check_time_limit_covers_every_window_and_leaves_none_running() -> None:
    model = window_model(by_marker)
    guard = build_guard(model, config=window_config(), timeout=0.1)

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(
            text_with(1000, {800: _HUNG}), Checkpoint.MCP_METADATA
        )

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "fail_mode"
    assert degraded(logs) == ["timeout"]
    assert model.stats == {"started": 3, "running": 0}


async def test_check_violation_found_cancels_the_windows_still_asked() -> None:
    model = window_model(by_marker)
    guard = build_guard(model, config=window_config(), timeout=20.0)

    result = await guard.check(
        text_with(1000, {100: _INJECTION, 800: _HUNG}), Checkpoint.TOOL_RESULT
    )

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "classifier"
    assert model.stats["running"] == 0


# --- over the window ceiling --------------------------------------------------------


@pytest.mark.parametrize(
    ("fail_mode", "decision"), [("deny", Decision.BLOCK), ("allow", Decision.PASS)]
)
async def test_check_tool_definition_over_the_ceiling_is_not_checked(
    fail_mode: FailMode, decision: Decision
) -> None:
    model = window_model(by_marker)
    guard = build_guard(model, config=window_config(max_windows=2), fail_mode=fail_mode)

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(text_with(1000), Checkpoint.MCP_METADATA)

    assert model.calls == []
    assert result.decision is decision
    assert result.decided_by == "fail_mode"
    assert degraded(logs) == ["content_too_long"]


async def test_check_tool_result_over_the_ceiling_passes_as_partially_checked() -> None:
    model = window_model(by_marker)
    guard = build_guard(model, config=window_config(max_windows=3))
    content = numbered(2000)

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(content, Checkpoint.TOOL_RESULT)

    assert result.decision is Decision.PASS
    assert result.decided_by == "fail_mode"
    assert degraded(logs) == ["content_partially_checked"]
    shown = [checked_text(call) for call in model.calls]
    assert len(shown) == 3
    assert content[:400] in shown
    assert content[-400:] in shown


@pytest.mark.parametrize("position", [100, 1990 - len(_INJECTION)])
async def test_check_tool_result_over_the_ceiling_blocks_a_violation_it_read(
    position: int,
) -> None:
    model = window_model(by_marker)
    guard = build_guard(model, config=window_config(max_windows=3))

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(
            text_with(2000, {position: _INJECTION}), Checkpoint.TOOL_RESULT
        )

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "classifier"
    assert degraded(logs) == []
