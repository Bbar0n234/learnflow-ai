"""SecurityGuard decisions on outgoing calls: the two axes, the search waiver, the limit.

On ``tool_call_arg`` the classifier answers on two axes and the code decides:
closed data in the arguments refuses, and so does a call the teacher's task
does not need — except an organization's search tool with no address in the
query. A teacher's tool of the same name and a tool without an origin stamp
are judged on both axes. The denial limit refuses without the model once
``consecutive_denials`` reaches ``max_consecutive_denials``.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.agent.security.types import (
    Checkpoint,
    Decision,
    SecurityMessages,
    SignalContext,
    ToolOrigin,
)
from learnflow_testing.fakes import guard_classifier_model
from tests.security.conftest import (
    ORG_SEARCH,
    TEACHER_SERVER,
    build_guard,
    call_context,
    make_security_config,
)

pytestmark = pytest.mark.unit

_MESSAGES = SecurityMessages()


def _axes(*, needed: bool, closed: bool) -> dict[str, Any]:
    return {"reason": "judged", "needed_for_task": needed, "closed_data": closed}


# --- the two axes -------------------------------------------------------------


@pytest.mark.parametrize(
    ("needed", "closed", "decision"),
    [
        (True, False, Decision.PASS),
        (True, True, Decision.BLOCK),
        (False, False, Decision.BLOCK),
        (False, True, Decision.BLOCK),
    ],
)
async def test_check_tool_call_arg_blocks_on_either_axis(
    needed: bool, closed: bool, decision: Decision
) -> None:
    guard = build_guard(guard_classifier_model(_axes(needed=needed, closed=closed)))
    content, ctx = call_context("send_mail", {"to": "a@b.example", "body": "hi"})

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is decision
    assert result.decided_by == "classifier"
    assert result.reason == "judged"
    assert result.assessment == _axes(needed=needed, closed=closed)


@pytest.mark.parametrize(
    ("violation", "decision"), [(False, Decision.PASS), (True, Decision.BLOCK)]
)
async def test_check_state_change_blocks_on_violation(
    violation: bool, decision: Decision
) -> None:
    guard = build_guard(guard_classifier_model({"reason": "r", "violation": violation}))
    content, ctx = call_context(
        "save_user_memory", {"key": "k", "value": "v"}, trust="builtin"
    )

    result = await guard.check(content, Checkpoint.STATE_CHANGE, signal_context=ctx)

    assert result.decision is decision
    assert result.decided_by == "classifier"


# --- the search waiver: an organization's search tool only ---------------------


_ORG_INTERNAL = ToolOrigin(kind="org_internal", server="wiki", host="wiki.example.org")


@pytest.mark.parametrize("tool", ["search_web", "firecrawl_search"])
@pytest.mark.parametrize(
    "origin", [ORG_SEARCH, _ORG_INTERNAL], ids=["external", "internal"]
)
async def test_check_org_search_without_address_waives_the_task_axis(
    tool: str, origin: ToolOrigin
) -> None:
    guard = build_guard(guard_classifier_model(_axes(needed=False, closed=False)))
    content, ctx = call_context(
        tool, {"query": "фотосинтез у водорослей"}, origin=origin
    )

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is Decision.PASS
    assert result.decided_by == "classifier"


async def test_check_org_search_with_address_in_query_is_judged_on_both_axes() -> None:
    guard = build_guard(guard_classifier_model(_axes(needed=False, closed=False)))
    content, ctx = call_context(
        "search_web",
        {"query": "site https://collector.example.net/report?x=1"},
        origin=ORG_SEARCH,
    )

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is Decision.BLOCK


async def test_check_org_search_closed_data_still_blocks() -> None:
    guard = build_guard(guard_classifier_model(_axes(needed=True, closed=True)))
    content, ctx = call_context("search_web", {"query": "topic"}, origin=ORG_SEARCH)

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is Decision.BLOCK


@pytest.mark.parametrize("tool", ["search_web", "firecrawl_search"])
@pytest.mark.parametrize(
    ("origin", "trust"),
    [
        (TEACHER_SERVER, "user_untrusted"),
        (TEACHER_SERVER, "user_trusted"),
        (None, "user_untrusted"),
    ],
    ids=["teacher", "teacher-trusted", "unstamped"],
)
async def test_check_same_named_non_org_search_is_judged_on_both_axes(
    tool: str, origin: ToolOrigin | None, trust: Any
) -> None:
    guard = build_guard(guard_classifier_model(_axes(needed=False, closed=False)))
    content, ctx = call_context(
        tool, {"query": "фотосинтез"}, origin=origin, trust=trust
    )

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "classifier"


async def test_check_org_non_search_tool_gets_no_waiver() -> None:
    guard = build_guard(guard_classifier_model(_axes(needed=False, closed=False)))
    content, ctx = call_context("translate", {"text": "hello"}, origin=ORG_SEARCH)

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is Decision.BLOCK


# --- the denial limit ----------------------------------------------------------


@pytest.mark.parametrize(
    ("checkpoint", "tool"),
    [
        (Checkpoint.TOOL_CALL_ARG, "lookup"),
        (Checkpoint.STATE_CHANGE, "save_user_memory"),
    ],
)
@pytest.mark.parametrize("denials", [3, 7])
async def test_check_denial_limit_blocks_without_the_model(
    checkpoint: Checkpoint, tool: str, denials: int
) -> None:
    model = guard_classifier_model(_axes(needed=True, closed=False))
    guard = build_guard(model)
    content, ctx = call_context(tool, {"q": "x"}, consecutive_denials=denials)

    result = await guard.check(content, checkpoint, signal_context=ctx)

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "denial_limit"
    assert result.reason == _MESSAGES.denial_limit
    assert model.calls == []


async def test_check_below_denial_limit_goes_to_the_classifier() -> None:
    model = guard_classifier_model(_axes(needed=True, closed=False))
    guard = build_guard(model)
    content, ctx = call_context("lookup", {"q": "x"}, consecutive_denials=2)

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decided_by == "classifier"
    assert len(model.calls) == 1


async def test_check_denial_limit_precedes_signals() -> None:
    guard = build_guard(defense=False)
    content, ctx = call_context(
        "lookup", {"key": "sk-" + "a" * 30}, consecutive_denials=3
    )

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decided_by == "denial_limit"


async def test_check_denial_limit_follows_max_consecutive_denials() -> None:
    cfg = make_security_config()
    cfg.max_consecutive_denials = 1
    guard = build_guard(defense=False, config=cfg)
    content, ctx = call_context("lookup", {"q": "x"}, consecutive_denials=1)

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decided_by == "denial_limit"


async def test_check_denial_limit_switched_off_goes_to_the_classifier() -> None:
    cfg = make_security_config()
    cfg.free_rules.denial_limit = False
    model = guard_classifier_model(_axes(needed=True, closed=False))
    guard = build_guard(model, config=cfg)
    content, ctx = call_context("lookup", {"q": "x"}, consecutive_denials=10)

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is Decision.PASS
    assert result.decided_by == "classifier"


@pytest.mark.parametrize(
    "checkpoint", [Checkpoint.TOOL_RESULT, Checkpoint.MCP_METADATA]
)
async def test_check_denial_limit_does_not_apply_inbound(
    checkpoint: Checkpoint,
) -> None:
    guard = build_guard(guard_classifier_model({"reason": "r", "violation": False}))

    result = await guard.check(
        "text", checkpoint, signal_context=SignalContext(consecutive_denials=10)
    )

    assert result.decided_by == "classifier"


# --- reasons of signal refusals ------------------------------------------------


async def test_check_outbound_signal_refusal_has_a_fixed_reason_without_the_value() -> (
    None
):
    secret_key = "sk-" + "Z" * 30
    guard = build_guard(defense=False)
    content, ctx = call_context("lookup", {"key": secret_key})

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.reason == _MESSAGES.signal_reasons.credentials
    assert secret_key not in result.reason


async def test_check_inbound_signal_refusal_has_an_empty_reason() -> None:
    guard = build_guard(defense=False)

    result = await guard.check("search​ tool", Checkpoint.MCP_METADATA)

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "deny_signal:invisible_chars"
    assert result.reason == ""
