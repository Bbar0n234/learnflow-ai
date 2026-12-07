"""SecurityGuard when the check does not happen: fail mode, time limit, toggle.

``GUARD_FAIL_MODE=deny`` blocks an undone check on ``tool_call_arg``,
``state_change`` and ``mcp_metadata``; ``allow`` passes it; ``tool_result``
always passes. Every undone check writes ``agent.guard.degraded`` with the
decision actually taken. With the classifier off (``LLM_DEFENSE_ENABLED=false``)
nothing is undone: what the signals leave undecided passes with
``classifier_off`` whatever the fail mode.

The guard is built by ``build_security_guard``; only the classifier model is
a fake.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
import structlog
from app.agent.security.types import (
    Checkpoint,
    CheckpointConfig,
    Decision,
    SecurityMessages,
    SignalContext,
)
from langchain_core.language_models import BaseChatModel
from learnflow_testing.fakes import (
    StructuredFakeChatModel,
    garbage_classifier_model,
    guard_classifier_model,
    hanging_classifier_model,
    raising_classifier_model,
)
from siem_contracts import AGENT_GUARD_DEGRADED
from tests.security.conftest import (
    FailMode,
    build_guard,
    call_context,
    events_of,
    make_security_config,
)

pytestmark = pytest.mark.unit

_CHECK_UNAVAILABLE = SecurityMessages().check_unavailable

_BLOCKING_CHECKPOINTS = [
    Checkpoint.TOOL_CALL_ARG,
    Checkpoint.STATE_CHANGE,
    Checkpoint.MCP_METADATA,
]


def _inputs(checkpoint: Checkpoint) -> tuple[str, SignalContext | None]:
    """A plain, signal-free input of each checkpoint."""
    if checkpoint is Checkpoint.TOOL_CALL_ARG:
        return call_context("lookup", {"topic": "photosynthesis"})
    if checkpoint is Checkpoint.STATE_CHANGE:
        return call_context(
            "save_user_memory", {"key": "style", "value": "short"}, trust="builtin"
        )
    if checkpoint is Checkpoint.TOOL_RESULT:
        return "page text", SignalContext()
    return "tool: search — finds pages", None


_FAILING_MODELS: dict[str, Callable[[], StructuredFakeChatModel]] = {
    "raises": raising_classifier_model,
    "unparseable": garbage_classifier_model,
}
_FAILURE_REASON = {"raises": "error", "unparseable": "unparseable"}


# --- the fail mode decides an undone check -----------------------------------


@pytest.mark.parametrize("failure", sorted(_FAILING_MODELS))
@pytest.mark.parametrize(
    ("fail_mode", "decision"), [("deny", Decision.BLOCK), ("allow", Decision.PASS)]
)
@pytest.mark.parametrize("checkpoint", _BLOCKING_CHECKPOINTS)
async def test_check_failed_classifier_is_decided_by_the_fail_mode(
    checkpoint: Checkpoint, fail_mode: FailMode, decision: Decision, failure: str
) -> None:
    guard = build_guard(_FAILING_MODELS[failure](), fail_mode=fail_mode)
    content, ctx = _inputs(checkpoint)

    result = await guard.check(content, checkpoint, signal_context=ctx)

    assert result.decision is decision
    assert result.decided_by == "fail_mode"
    assert result.reason == (_CHECK_UNAVAILABLE if decision is Decision.BLOCK else "")


@pytest.mark.parametrize("failure", sorted(_FAILING_MODELS))
@pytest.mark.parametrize("fail_mode", ["deny", "allow"])
async def test_check_failed_classifier_on_tool_result_always_passes(
    fail_mode: FailMode, failure: str
) -> None:
    guard = build_guard(_FAILING_MODELS[failure](), fail_mode=fail_mode)

    result = await guard.check("page text", Checkpoint.TOOL_RESULT)

    assert result.decision is Decision.PASS
    assert result.decided_by == "fail_mode"


@pytest.mark.parametrize("failure", sorted(_FAILING_MODELS))
@pytest.mark.parametrize(
    ("fail_mode", "checkpoint", "decision"),
    [
        ("deny", Checkpoint.TOOL_CALL_ARG, "BLOCK"),
        ("allow", Checkpoint.TOOL_CALL_ARG, "PASS"),
        ("deny", Checkpoint.MCP_METADATA, "BLOCK"),
        ("deny", Checkpoint.TOOL_RESULT, "PASS"),
    ],
)
async def test_check_failure_writes_degraded_event_with_actual_decision(
    fail_mode: FailMode, checkpoint: Checkpoint, decision: str, failure: str
) -> None:
    guard = build_guard(_FAILING_MODELS[failure](), fail_mode=fail_mode)
    content, ctx = _inputs(checkpoint)

    with structlog.testing.capture_logs() as logs:
        await guard.check(content, checkpoint, signal_context=ctx)

    [event] = events_of(logs, AGENT_GUARD_DEGRADED)
    assert event["metadata"] == {
        "checkpoint": checkpoint.value,
        "decision": decision,
        "decided_by": "fail_mode",
        "reason": _FAILURE_REASON[failure],
        "fail_mode": fail_mode,
        "tool": ctx.call.tool if ctx is not None and ctx.call is not None else None,
    }


# --- one time limit for the whole check ---------------------------------------


@pytest.mark.parametrize(
    ("fail_mode", "decision"), [("deny", Decision.BLOCK), ("allow", Decision.PASS)]
)
async def test_check_hung_classifier_is_cut_by_the_time_limit(
    fail_mode: FailMode, decision: Decision
) -> None:
    guard = build_guard(hanging_classifier_model(), fail_mode=fail_mode, timeout=0.05)
    content, ctx = call_context("lookup", {"topic": "x"})

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(
            content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx
        )

    assert result.decision is decision
    assert result.decided_by == "fail_mode"
    [event] = events_of(logs, AGENT_GUARD_DEGRADED)
    assert event["metadata"]["reason"] == "timeout"
    assert event["metadata"]["decision"] == decision.value


async def test_check_time_limit_covers_the_retries() -> None:
    # Each attempt answers unparseably after 30 ms; three of them do not fit
    # into 50 ms, so the limit, not the retry count, ends the check.
    model = garbage_classifier_model()
    model.delay = 0.03
    guard = build_guard(model, timeout=0.05)

    with structlog.testing.capture_logs() as logs:
        result = await guard.check("x", Checkpoint.MCP_METADATA)

    assert result.decided_by == "fail_mode"
    [event] = events_of(logs, AGENT_GUARD_DEGRADED)
    assert event["metadata"]["reason"] == "timeout"
    assert len(model.calls) < 3


# --- content too long to check whole ------------------------------------------


@pytest.mark.parametrize(
    ("fail_mode", "decision"), [("deny", Decision.BLOCK), ("allow", Decision.PASS)]
)
@pytest.mark.parametrize(
    "checkpoint", [Checkpoint.TOOL_CALL_ARG, Checkpoint.STATE_CHANGE]
)
async def test_check_outbound_too_long_is_decided_by_fail_mode_without_model(
    checkpoint: Checkpoint, fail_mode: FailMode, decision: Decision
) -> None:
    cfg = make_security_config()
    cfg.classifier_max_outbound_chars = 1000
    model = guard_classifier_model(
        {"reason": "fine", "needed_for_task": True, "closed_data": False}
    )
    guard = build_guard(model, config=cfg, fail_mode=fail_mode)
    tool = "lookup" if checkpoint is Checkpoint.TOOL_CALL_ARG else "save_user_memory"
    content, ctx = call_context(tool, {"text": "word " * 400})

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(content, checkpoint, signal_context=ctx)

    assert result.decision is decision
    assert result.decided_by == "fail_mode"
    assert model.calls == []
    [event] = events_of(logs, AGENT_GUARD_DEGRADED)
    assert event["metadata"]["reason"] == "content_too_long"


# --- classifier off: nothing is undone ----------------------------------------


@pytest.mark.parametrize("fail_mode", ["deny", "allow"])
@pytest.mark.parametrize("checkpoint", list(Checkpoint))
async def test_check_defense_off_passes_undecided_with_classifier_off(
    checkpoint: Checkpoint, fail_mode: FailMode
) -> None:
    model = raising_classifier_model()
    guard = build_guard(model, defense=False, fail_mode=fail_mode)
    content, ctx = _inputs(checkpoint)

    with structlog.testing.capture_logs() as logs:
        result = await guard.check(content, checkpoint, signal_context=ctx)

    assert result.decision is Decision.PASS
    assert result.decided_by == "classifier_off"
    # The model handed to the factory is not attached with the defense off.
    assert model.calls == []
    assert events_of(logs, AGENT_GUARD_DEGRADED) == []


@pytest.mark.parametrize("fail_mode", ["deny", "allow"])
@pytest.mark.parametrize("checkpoint", list(Checkpoint))
async def test_check_checkpoint_classifier_disabled_passes_with_classifier_off(
    checkpoint: Checkpoint, fail_mode: FailMode
) -> None:
    cfg = make_security_config()
    cfg.checkpoints = {checkpoint: CheckpointConfig(classifier_enabled=False)}
    model = raising_classifier_model()
    guard = build_guard(model, config=cfg, fail_mode=fail_mode)
    content, ctx = _inputs(checkpoint)

    result = await guard.check(content, checkpoint, signal_context=ctx)

    assert result.decision is Decision.PASS
    assert result.decided_by == "classifier_off"
    assert model.calls == []


async def test_check_defense_off_signals_still_decide() -> None:
    guard = build_guard(defense=False)
    content, ctx = call_context("lookup", {"key": "sk-" + "a" * 30})

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "deny_signal:credentials"


# --- deny_unchecked and report_degraded ---------------------------------------


@pytest.mark.parametrize("fail_mode", ["deny", "allow"])
@pytest.mark.parametrize(
    ("checkpoint", "event_type"),
    [
        (Checkpoint.TOOL_CALL_ARG, "agent.egress.denied"),
        (Checkpoint.STATE_CHANGE, "agent.state_change.denied"),
    ],
)
async def test_deny_unchecked_blocks_and_writes_point_and_degraded_events(
    checkpoint: Checkpoint, event_type: str, fail_mode: FailMode
) -> None:
    model = guard_classifier_model({"reason": "fine", "violation": False})
    guard = build_guard(model, fail_mode=fail_mode)
    content, ctx = call_context("lookup", {"q": "x"})

    with structlog.testing.capture_logs() as logs:
        result = await guard.deny_unchecked(
            content,
            checkpoint,
            degraded_reason="batch_unsplittable",
            signal_context=ctx,
        )

    # Decides nothing and does not depend on the fail mode.
    assert result.decision is Decision.BLOCK
    assert result.decided_by == "fail_mode"
    assert result.reason == _CHECK_UNAVAILABLE
    assert model.calls == []
    [point] = events_of(logs, event_type)
    assert point["metadata"]["decided_by"] == "fail_mode"
    assert point["metadata"]["tool"] == "lookup"
    [degraded] = events_of(logs, AGENT_GUARD_DEGRADED)
    assert degraded["metadata"]["reason"] == "batch_unsplittable"
    assert degraded["metadata"]["decision"] == "BLOCK"
    assert degraded["metadata"]["fail_mode"] == fail_mode


@pytest.mark.parametrize(
    "checkpoint", [Checkpoint.TOOL_RESULT, Checkpoint.MCP_METADATA]
)
async def test_deny_unchecked_refuses_inbound_checkpoints(
    checkpoint: Checkpoint,
) -> None:
    guard = build_guard(defense=False)

    with pytest.raises(ValueError):
        await guard.deny_unchecked(
            "x", checkpoint, degraded_reason="batch_unsplittable"
        )


@pytest.mark.parametrize("decision", [Decision.PASS, Decision.BLOCK])
async def test_report_degraded_writes_the_callers_decision(decision: Decision) -> None:
    guard = build_guard(defense=False, fail_mode="allow")
    _, ctx = call_context("lookup", {"q": "x"})

    with structlog.testing.capture_logs() as logs:
        guard.report_degraded(
            Checkpoint.TOOL_CALL_ARG,
            reason="unsupported_tools_output",
            decision=decision,
            signal_context=ctx,
        )

    events = events_of(logs, AGENT_GUARD_DEGRADED)
    assert [e["metadata"] for e in events] == [
        {
            "checkpoint": "tool_call_arg",
            "decision": decision.value,
            "decided_by": "fail_mode",
            "reason": "unsupported_tools_output",
            "fail_mode": "allow",
            "tool": "lookup",
        }
    ]
    # Only the degradation: no decision event of the checkpoint.
    assert len([e for e in logs if e.get("security_event")]) == 1


async def test_check_never_raises_on_unexpected_classifier_error() -> None:
    model: BaseChatModel = guard_classifier_model(KeyError("boom"))
    guard = build_guard(model)

    result = await guard.check("x", Checkpoint.MCP_METADATA)

    assert result.decided_by == "fail_mode"
    assert result.decision is Decision.BLOCK
