"""Verdict/Checkpoint type tables — the two layers that must not be conflated.

``VERDICT_TO_LEVEL`` is the Langfuse *observability* level (not block/redact);
``direction_of`` maps a checkpoint to inbound/outbound. Both are single sources
of truth, so a dedicated guard catches silent drift.
"""

from __future__ import annotations

import pytest
from app.agent.security.config import load_security_config
from app.agent.security.types import (
    VERDICT_TO_LEVEL,
    Checkpoint,
    Direction,
    LLMExtraBody,
    ProviderOptions,
    ReasoningOptions,
    Verdict,
    direction_of,
)


@pytest.mark.unit
def test_verdict_to_level_is_the_observability_mapping() -> None:
    # Observability level, NOT the action layer (which gates on INJECTION only).
    assert VERDICT_TO_LEVEL == {
        Verdict.CLEAN: "DEFAULT",
        Verdict.SUSPICIOUS: "WARNING",
        Verdict.INJECTION: "ERROR",
    }


@pytest.mark.unit
def test_verdict_to_level_covers_every_verdict() -> None:
    assert set(VERDICT_TO_LEVEL) == set(Verdict)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("checkpoint", "expected"),
    [
        (Checkpoint.TOOL_RESULT, Direction.INBOUND),
        (Checkpoint.MCP_METADATA, Direction.INBOUND),
        (Checkpoint.TOOL_CALL_ARG, Direction.OUTBOUND),
    ],
)
def test_direction_of_maps_each_checkpoint(
    checkpoint: Checkpoint, expected: Direction
) -> None:
    assert direction_of(checkpoint) is expected


@pytest.mark.unit
def test_direction_of_covers_every_checkpoint() -> None:
    # No checkpoint silently missing from the direction map.
    for cp in Checkpoint:
        assert direction_of(cp) in (Direction.INBOUND, Direction.OUTBOUND)


# --- LLMExtraBody.as_dict: only emit set fields ---------------------------


@pytest.mark.unit
def test_extra_body_defaults_to_empty_dict() -> None:
    # Nothing enabled -> no extra body sent to the model.
    assert LLMExtraBody().as_dict() == {}


@pytest.mark.unit
def test_extra_body_emits_include_reasoning_flag() -> None:
    assert LLMExtraBody(include_reasoning=True).as_dict() == {"include_reasoning": True}


@pytest.mark.unit
def test_extra_body_emits_reasoning_options_dropping_none() -> None:
    body = LLMExtraBody(reasoning=ReasoningOptions(effort="high"))

    assert body.as_dict() == {"reasoning": {"effort": "high"}}


@pytest.mark.unit
def test_extra_body_omits_empty_reasoning_options() -> None:
    # effort=None collapses to an empty dict after exclude_none -> field dropped.
    body = LLMExtraBody(reasoning=ReasoningOptions(effort=None))

    assert body.as_dict() == {}


@pytest.mark.unit
def test_extra_body_emits_reasoning_token_ceiling() -> None:
    body = LLMExtraBody(reasoning=ReasoningOptions(max_tokens=64, exclude=False))

    assert body.as_dict() == {"reasoning": {"max_tokens": 64, "exclude": False}}


@pytest.mark.unit
def test_reasoning_options_reject_effort_together_with_max_tokens() -> None:
    # OpenRouter answers 400 to both at once; fail at config load instead.
    with pytest.raises(ValueError, match="effort or max_tokens"):
        ReasoningOptions(effort="minimal", max_tokens=64)


@pytest.mark.unit
def test_extra_body_emits_provider_pin_with_require_parameters() -> None:
    body = LLMExtraBody(provider=ProviderOptions(order=["parasail/fp8"]))

    assert body.as_dict() == {
        "provider": {
            "order": ["parasail/fp8"],
            "allow_fallbacks": False,
            "require_parameters": True,
        }
    }


@pytest.mark.unit
def test_provider_options_require_at_least_one_provider() -> None:
    with pytest.raises(ValueError):
        ProviderOptions(order=[])


@pytest.mark.unit
def test_shipped_classifier_config_pins_provider_and_lowest_reasoning() -> None:
    cfg = load_security_config().llm_classifier

    assert cfg.model == "z-ai/glm-5.3-flash"
    assert cfg.extra_body.reasoning is not None
    assert cfg.extra_body.reasoning.effort == "minimal"
    body = cfg.extra_body.as_dict()
    assert body["provider"]["order"] == ["parasail/fp8"]
    assert body["provider"]["require_parameters"] is True
    assert body["provider"]["allow_fallbacks"] is False
