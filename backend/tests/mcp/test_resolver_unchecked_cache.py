"""How long the resolver caches a tool list that lacks a tool for want of a check.

A tool withheld because its check did not happen — the check crashed, or the
fail mode refused it — should come back once the classifier does: such a list
is cached for ``UNCHECKED_CACHE_TTL_SECONDS`` at most, not for the whole TTL.
A refusal by the classifier is a decision and keeps the full TTL, and so
does a pass by ``GUARD_FAIL_MODE=allow``: the organization chose it. A tool
description too long to check whole is never remembered as passed.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from app.agent.security.types import (
    DECIDED_BY_CLASSIFIER,
    DECIDED_BY_FAIL_MODE,
    Checkpoint,
    Decision,
    LLMClassifierConfig,
    SecurityConfig,
)
from app.services.mcp_tool_resolver import (
    DEFAULT_CACHE_TTL_SECONDS,
    UNCHECKED_CACHE_TTL_SECONDS,
)
from learnflow_testing.fakes import StubGuard, guard_classifier_model

from tests.mcp.conftest import (
    Clock,
    ResolverRig,
    SpyGuard,
    ToolSpec,
    make_server,
)
from tests.security.conftest import build_guard

pytestmark = pytest.mark.unit

RigFactory = Callable[..., ResolverRig]


def _crashing_guard() -> StubGuard:
    def _crash(content: str, checkpoint: Checkpoint, ctx: Any) -> Any:
        raise RuntimeError("check blew up")

    return StubGuard(responder=_crash)


@pytest.mark.parametrize(
    "guard_factory",
    [
        lambda: StubGuard(Decision.BLOCK, decided_by=DECIDED_BY_FAIL_MODE),
        _crashing_guard,
    ],
    ids=["fail-mode-deny", "check-crashed"],
)
async def test_resolve_list_withheld_for_want_of_a_check_is_asked_again_soon(
    make_rig: RigFactory, clock: Clock, guard_factory: Callable[[], StubGuard]
) -> None:
    guard = guard_factory()
    rig = make_rig(guard)
    rig.add("user", make_server("weather", [ToolSpec("forecast")]))
    assert await rig.names() == []

    clock.now += UNCHECKED_CACHE_TTL_SECONDS - 1
    await rig.resolve()
    cached_calls = len(guard.call_records)
    clock.now += 2
    await rig.resolve()

    assert cached_calls == 1
    assert len(guard.call_records) == 2
    assert rig.fetches == 2


async def test_resolve_tool_comes_back_once_the_check_works_again(
    make_rig: RigFactory, clock: Clock
) -> None:
    guard = StubGuard(Decision.BLOCK, decided_by=DECIDED_BY_FAIL_MODE)
    rig = make_rig(guard)
    rig.add("user", make_server("weather", [ToolSpec("forecast")]))
    assert await rig.names() == []

    guard.decision, guard.decided_by = Decision.PASS, DECIDED_BY_CLASSIFIER
    clock.now += UNCHECKED_CACHE_TTL_SECONDS + 1

    assert await rig.names() == ["forecast"]
    # Checked now: the list is cached for the whole TTL again.
    clock.now += UNCHECKED_CACHE_TTL_SECONDS + 1
    await rig.resolve()
    assert rig.fetches == 2


@pytest.mark.parametrize(
    ("decision", "decided_by", "served"),
    [
        (Decision.BLOCK, DECIDED_BY_CLASSIFIER, []),
        (Decision.PASS, DECIDED_BY_FAIL_MODE, ["forecast"]),
    ],
    ids=["classifier-refused", "fail-mode-allow"],
)
async def test_resolve_list_after_a_decision_keeps_the_full_ttl(
    make_rig: RigFactory,
    clock: Clock,
    decision: Decision,
    decided_by: str,
    served: list[str],
) -> None:
    guard = StubGuard(decision, decided_by=decided_by)
    rig = make_rig(guard)
    rig.add("user", make_server("weather", [ToolSpec("forecast")]))
    assert await rig.names() == served

    clock.now += UNCHECKED_CACHE_TTL_SECONDS + 1
    await rig.resolve()
    fetches_within_ttl = rig.fetches
    clock.now += DEFAULT_CACHE_TTL_SECONDS
    await rig.resolve()

    assert fetches_within_ttl == 1
    assert rig.fetches == 2


async def test_resolve_invalidate_drops_a_list_withheld_for_want_of_a_check(
    make_rig: RigFactory, clock: Clock
) -> None:
    guard = StubGuard(Decision.BLOCK, decided_by=DECIDED_BY_FAIL_MODE)
    rig = make_rig(guard)
    rig.add("user", make_server("weather", [ToolSpec("forecast")]))
    assert await rig.names() == []
    guard.decision, guard.decided_by = Decision.PASS, DECIDED_BY_CLASSIFIER

    rig.invalidate_all()

    assert await rig.names() == ["forecast"]
    assert rig.fetches == 2


@pytest.mark.parametrize("fail_mode", ["deny", "allow"])
async def test_resolve_description_too_long_to_check_is_not_remembered(
    make_rig: RigFactory, fail_mode: Any
) -> None:
    config = SecurityConfig(
        llm_classifier=LLMClassifierConfig(model="fake-model"),
        classifier_content_chars=400,
        classifier_window_overlap_chars=50,
        classifier_max_inbound_windows=2,
    )
    model = guard_classifier_model({"reason": "fine", "violation": False})
    guard = SpyGuard(build_guard(model, config=config, fail_mode=fail_mode))
    rig = make_rig(guard)
    rig.add(
        "user",
        make_server("weather", [ToolSpec("forecast", "Forecast. " * 200)]),
    )

    first = await rig.names()
    rig.invalidate_all()
    second = await rig.names()

    assert first == second == ([] if fail_mode == "deny" else ["forecast"])
    assert model.calls == []
    assert guard.tools == ["forecast", "forecast"]
