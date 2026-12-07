"""The decoding budget: decoys cannot spend it for the value that matters.

Encoded runs are decoded up to a ceiling per argument value and per call.
Every value has its own share and, over the call's ceiling, the values take
turns, so a value full of encoded decoys cannot push another value's key out
of the deny signals' sight. A call that still left something undecoded is
flagged ``decode_budget_exhausted`` and the classifier is told so.
"""

from __future__ import annotations

import base64
from typing import Any

import pytest
from app.agent.security.detectors.decoding import DECODE_BUDGET_NOTE
from app.agent.security.types import Checkpoint, SecurityConfig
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
_FLAG = "decode_budget_exhausted"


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


async def test_exhausted_budget_is_flagged_and_told_to_the_classifier() -> None:
    flags, envelope = await _classified({"notes": _decoys(70)})

    assert _FLAG in flags
    facts = envelope.split("<code_facts>")[1].split("</code_facts>")[0]
    assert DECODE_BUDGET_NOTE in facts


async def test_budget_within_the_share_is_not_flagged() -> None:
    flags, envelope = await _classified({"notes": _decoys(10)})

    assert _FLAG not in flags
    assert DECODE_BUDGET_NOTE not in envelope


async def test_signals_switched_off_give_no_budget_flag() -> None:
    cfg = make_security_config()
    cfg.free_rules.signals.enabled = False

    flags, envelope = await _classified({"notes": _decoys(70)}, cfg)

    assert _FLAG not in flags
    assert DECODE_BUDGET_NOTE not in envelope
