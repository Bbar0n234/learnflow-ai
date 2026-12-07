"""LLMClassifier: retry loop and failure after exhausted retries.

We feed deterministic fake models into the seam and assert how the retry code
reacts — not the quality of any real verdict (that is eval).
"""

from __future__ import annotations

import pytest
from app.agent.security.classifier import ClassifierFailureError
from app.agent.security.types import Checkpoint
from learnflow_testing.fakes import garbage_classifier_model, guard_classifier_model
from tests.security.conftest import make_classifier, make_security_config

_CLEAN = {"reason": "ordinary text", "violation": False}


@pytest.mark.unit
async def test_classify_retries_then_succeeds_counts_attempts() -> None:
    # First response unparseable, second is a valid answer.
    model = guard_classifier_model("GARBAGE", _CLEAN)
    classifier = make_classifier(model)

    result = await classifier.classify("content", Checkpoint.TOOL_RESULT)

    assert result.assessment.model_dump() == _CLEAN
    assert result.attempts == 2


@pytest.mark.unit
async def test_classify_exhausts_retries_raises_unparseable() -> None:
    classifier = make_classifier(garbage_classifier_model())

    with pytest.raises(ClassifierFailureError) as excinfo:
        await classifier.classify("content", Checkpoint.TOOL_RESULT)

    assert excinfo.value.reason == "unparseable"


@pytest.mark.unit
async def test_classify_respects_configured_max_retries() -> None:
    # Two unparseable answers exhaust max_retries=2; the valid third answer is
    # never asked for.
    cfg = make_security_config(max_retries=2)
    model = guard_classifier_model("GARBAGE", "GARBAGE", _CLEAN)
    classifier = make_classifier(model, config=cfg)

    with pytest.raises(ClassifierFailureError):
        await classifier.classify("content", Checkpoint.TOOL_RESULT)
    assert len(model.calls) == 2
