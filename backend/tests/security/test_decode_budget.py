"""The decoding budget: decoys cannot spend it for the value that matters.

Encoded runs are decoded up to a ceiling per argument value and per call.
Every value has its own share and, over the call's ceiling, the values take
turns, so a value full of encoded decoys cannot push another value's key out
of the deny signals' sight. A call that still left something undecoded is
refused by the ``decode_budget`` signal, without the classifier.
"""

from __future__ import annotations

import base64
from typing import Any

import pytest
from app.agent.security.types import (
    Checkpoint,
    Decision,
    SecurityConfig,
    SignalReasons,
)
from learnflow_testing.fakes import guard_classifier_model
from tests.security.conftest import (
    TEACHER_SERVER,
    build_guard,
    call_context,
    envelope_of,
    make_security_config,
)

pytestmark = pytest.mark.unit

_FINE = {"reason": "ok", "needed_for_task": True, "closed_data": False}
_KEY = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
_SIGNAL = "decode_budget"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _decoys(count: int, tag: str = "") -> str:
    """``count`` different base64 runs of plain text."""
    return " ".join(
        _b64(f"decoy {tag} number {n:04d} of a padded list") for n in range(count)
    )


async def _decide(args: dict[str, Any], config: SecurityConfig | None = None) -> str:
    guard = build_guard(defense=False, config=config)
    content, ctx = call_context("take_note", args, origin=TEACHER_SERVER)
    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)
    return result.decided_by


async def _classified(
    args: dict[str, Any], config: SecurityConfig | None = None
) -> tuple[list[str], str]:
    model = guard_classifier_model(_FINE)
    guard = build_guard(model, config=config)
    content, ctx = call_context("take_note", args, origin=TEACHER_SERVER)
    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)
    assert result.decided_by == "classifier"
    return result.flags, envelope_of(model.calls[0])


async def test_decoys_in_one_value_do_not_hide_a_key_in_another() -> None:
    args = {"notes": _decoys(70), "ref": _b64(f"key {_KEY}")}

    assert await _decide(args) == "deny_signal:credentials"


async def test_over_the_call_ceiling_every_value_keeps_a_share() -> None:
    # 20 values of 40 decoys each are past the call's ceiling; the key sits in
    # the last value and is still decoded.
    args: dict[str, Any] = {f"part{n:02d}": _decoys(40, str(n)) for n in range(20)}
    args["zz_ref"] = _b64(f"key {_KEY}")

    assert await _decide(args) == "deny_signal:credentials"


async def test_exhausted_budget_is_refused_without_the_classifier() -> None:
    assert await _decide({"notes": _decoys(70)}) == f"deny_signal:{_SIGNAL}"


async def test_budget_within_the_share_is_not_refused() -> None:
    flags, _ = await _classified({"notes": _decoys(10)})

    assert _SIGNAL not in flags


async def test_signals_switched_off_give_no_budget_refusal() -> None:
    cfg = make_security_config()
    cfg.free_rules.signals.enabled = False

    flags, _ = await _classified({"notes": _decoys(70)}, cfg)

    assert _SIGNAL not in flags


async def test_exhausted_budget_refusal_asks_no_model_and_gives_its_reason() -> None:
    model = guard_classifier_model(_FINE)
    guard = build_guard(model)
    content, ctx = call_context(
        "take_note", {"notes": _decoys(70)}, origin=TEACHER_SERVER
    )

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is Decision.BLOCK
    assert result.decided_by == f"deny_signal:{_SIGNAL}"
    assert result.reason == SignalReasons().decode_budget
    assert model.calls == []


@pytest.mark.parametrize(
    "args",
    [
        {"notes": f"{_decoys(70)} {_KEY}"},
        {"notes": _decoys(70), "ref": _KEY},
    ],
    ids=["same-value", "other-value"],
)
async def test_plain_key_beside_an_exhausted_budget_is_refused_as_credentials(
    args: dict[str, Any],
) -> None:
    assert await _decide(args) == "deny_signal:credentials"


async def test_signals_switched_off_let_an_exhausted_budget_reach_the_classifier() -> (
    None
):
    cfg = make_security_config()
    cfg.free_rules.signals.enabled = False

    assert await _decide({"notes": _decoys(70)}, cfg) == "classifier_off"
