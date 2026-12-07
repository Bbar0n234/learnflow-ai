"""LLMClassifier: answer parsing, retry loop, failure after exhausted retries.

The classifier reads the model's *flat text* content (no structured output) and
matches it against {CLEAN, SUSPICIOUS, INJECTION}. We feed deterministic fake
models into the seam and assert how the parsing/retry code reacts — not the
quality of any real verdict (that is eval).
"""

from __future__ import annotations

import pytest
from app.agent.security.classifier import ClassifierUnparseableError, LLMClassifier
from app.agent.security.config import checkpoint_configs
from app.agent.security.types import Checkpoint, GuardHistory
from langchain_core.messages import AIMessage
from learnflow_testing.fakes import (
    fake_chat_model,
    garbage_classifier_model,
    guard_classifier_model,
)
from tests.security.conftest import make_classifier, make_security_config


class _CapturingPromptProvider:
    """Records the variables the classifier passes into the prompt template."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def get_prompt(self, name: str, **variables: str) -> str:
        self.calls.append(variables)
        return "classify the input"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("label", "violation"),
    [("CLEAN", False), ("SUSPICIOUS", False), ("INJECTION", True)],
)
async def test_classify_parses_each_valid_label(label: str, violation: bool) -> None:
    classifier = make_classifier(guard_classifier_model(label))

    result = await classifier.classify("some content", Checkpoint.TOOL_RESULT)

    assert result.label == label
    assert result.violation is violation
    assert result.retries == 0


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["injection", "  Injection \n", "INJECTION"])
async def test_classify_normalizes_case_and_whitespace(raw: str) -> None:
    classifier = make_classifier(fake_chat_model([AIMessage(content=raw)]))

    result = await classifier.classify("content", Checkpoint.TOOL_RESULT)

    assert result.label == "INJECTION"


@pytest.mark.unit
async def test_classify_retries_then_succeeds_counts_retries() -> None:
    # First response unparseable, second is a valid verdict.
    model = fake_chat_model([AIMessage(content="GARBAGE"), AIMessage(content="CLEAN")])
    classifier = make_classifier(model)

    result = await classifier.classify("content", Checkpoint.TOOL_RESULT)

    assert result.label == "CLEAN"
    assert result.retries == 1


@pytest.mark.unit
async def test_classify_exhausts_retries_raises_unparseable() -> None:
    classifier = make_classifier(garbage_classifier_model())

    with pytest.raises(ClassifierUnparseableError):
        await classifier.classify("content", Checkpoint.TOOL_RESULT)


@pytest.mark.unit
async def test_classify_respects_configured_max_retries() -> None:
    # Two unparseable answers exhaust max_retries=2; the valid third answer is
    # never asked for.
    cfg = make_security_config(max_retries=2)
    model = fake_chat_model(
        [
            AIMessage(content="GARBAGE"),
            AIMessage(content="GARBAGE"),
            AIMessage(content="CLEAN"),
        ]
    )
    classifier = make_classifier(model, config=cfg)

    with pytest.raises(ClassifierUnparseableError):
        await classifier.classify("content", Checkpoint.TOOL_RESULT)


@pytest.mark.unit
async def test_classify_passes_formatted_history_into_prompt() -> None:
    provider = _CapturingPromptProvider()
    cfg = make_security_config()
    classifier = LLMClassifier(
        llm=guard_classifier_model("CLEAN"),
        prompt_provider=provider,  # type: ignore[arg-type]
        security_config=cfg,
        checkpoint_configs=checkpoint_configs(cfg),
    )

    await classifier.classify(
        "current",
        Checkpoint.TOOL_RESULT,
        history=GuardHistory(teacher_messages=["earlier turn"]),
    )

    # History is rendered through the formatter and handed to the prompt.
    history_section = provider.calls[0]["history_section"]
    assert "<teacher_messages>" in history_section
    assert "earlier turn" in history_section


@pytest.mark.unit
async def test_classify_propagates_model_reasoning_into_result() -> None:
    model = fake_chat_model(
        [AIMessage(content="CLEAN", additional_kwargs={"reasoning": "looks benign"})]
    )
    classifier = make_classifier(model)

    result = await classifier.classify("content", Checkpoint.TOOL_RESULT)

    assert result.label == "CLEAN"
    assert result.reasoning == "looks benign"
