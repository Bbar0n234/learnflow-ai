from __future__ import annotations

import json
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import openai
import structlog
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import Runnable, RunnableConfig
from pydantic import BaseModel, ValidationError

from app.agent.security.content import build_envelope, cut_middle
from app.agent.security.history_formatter import format_for_classifier
from app.agent.security.types import (
    Checkpoint,
    CheckpointConfig,
    Direction,
    GuardHistory,
    SecurityConfig,
    StructuredOutputMethod,
    ToolCallAssessment,
    ViolationAssessment,
    direction_of,
)
from app.infra.llm import extract_usage

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from app.agent.security.observer import ObservationHandle
    from app.infra.prompt_provider import PromptProvider

logger = structlog.get_logger()

Assessment = ToolCallAssessment | ViolationAssessment

# Failure reasons the guard reports in ``agent.guard.degraded``.
FAILURE_UNPARSEABLE = "unparseable"
FAILURE_LENGTH = "length"
FAILURE_CONTENT_TOO_LONG = "content_too_long"


def assessment_model(checkpoint: Checkpoint) -> type[Assessment]:
    """Answer schema of a checkpoint: two axes on ``tool_call_arg``, one elsewhere."""
    if checkpoint is Checkpoint.TOOL_CALL_ARG:
        return ToolCallAssessment
    return ViolationAssessment


def _schema_spec(
    model: type[Assessment], method: StructuredOutputMethod
) -> dict[str, Any]:
    """The answer schema as a dict, the form ``with_structured_output`` takes.

    A dict rather than the Pydantic class: with the class an unparseable
    answer raises inside the model call, which loses the raw response and the
    ``llm.usage`` record of that call. The developer docstring is dropped so
    it does not reach the model.
    """
    schema = model.model_json_schema()
    schema.pop("description", None)
    if method == "json_schema":
        return {"name": model.__name__, "strict": True, "schema": schema}
    return {"title": model.__name__, "description": "Answer of the check", **schema}


@dataclass(frozen=True)
class ClassifierAnswer:
    """A parsed classifier answer and the attempt that produced it."""

    assessment: Assessment
    attempts: int


class ClassifierFailureError(Exception):
    """The classifier gave no usable answer; ``reason`` names why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LLMClassifier:
    """One prompt frame with per-checkpoint slots, a structured answer.

    The system message is the checkpoint's frame and is the same for every
    call of that checkpoint; the request itself goes as one envelope message
    (see ``build_envelope``). The structured-output wrapper sits on top of the
    model built by ``create_guard_llm``, so that model's ``llm.usage`` handler
    fires on every attempt.
    """

    def __init__(
        self,
        llm: BaseChatModel,
        prompt_provider: PromptProvider,
        security_config: SecurityConfig,
        checkpoint_configs: dict[Checkpoint, CheckpointConfig],
    ) -> None:
        self._prompt_provider = prompt_provider
        self._config = security_config
        self._checkpoint_configs = checkpoint_configs
        method = security_config.llm_classifier.structured_output_method
        self._chains: dict[type[Assessment], Runnable[Any, Any]] = {
            model: llm.with_structured_output(
                _schema_spec(model, method), method=method, include_raw=True
            )
            for model in (ToolCallAssessment, ViolationAssessment)
        }

    def _system_prompt(self, checkpoint: Checkpoint) -> str:
        cfg = self._checkpoint_configs.get(checkpoint) or CheckpointConfig()
        closed_data = self._config.closed_data.strip()
        return self._prompt_provider.get_prompt(
            "security-classifier",
            checkpoint_description=cfg.description.strip(),
            checkpoint_specifics_section=cfg.specifics.strip(),
            closed_data_section=(
                f"<closed_data>\n{closed_data}\n</closed_data>" if closed_data else ""
            ),
        )

    def _envelope(
        self,
        content: str,
        checkpoint: Checkpoint,
        history: GuardHistory | None,
        code_facts: Sequence[str],
    ) -> str:
        facts = list(code_facts)
        if direction_of(checkpoint) is Direction.OUTBOUND:
            # Never cut: closed data in a retelling hides in the middle of a
            # long argument. Too long to check whole means no check.
            checked_size = len(content) + sum(len(fact) for fact in facts)
            if checked_size > self._config.classifier_max_outbound_chars:
                raise ClassifierFailureError(FAILURE_CONTENT_TOO_LONG)
            shown = content
        else:
            shown, cut_note = cut_middle(content, self._config.classifier_content_chars)
            if cut_note is not None:
                facts.append(cut_note)
        history_section = (
            format_for_classifier(history, self._config.classifier_history_chars)
            if history is not None
            else ""
        )
        return build_envelope(
            shown,
            nonce=secrets.token_hex(8),
            history_section=history_section,
            code_facts=facts,
        )

    async def classify(
        self,
        content: str,
        checkpoint: Checkpoint,
        history: GuardHistory | None = None,
        *,
        code_facts: Sequence[str] = (),
        observation: ObservationHandle | None = None,
    ) -> ClassifierAnswer:
        """Ask the model, retrying unparseable answers up to ``max_retries``.

        Raises ``ClassifierFailureError`` when no usable answer came back or
        the content is too long to check; any other exception of the model
        call propagates. The overall time limit is the caller's.
        """
        envelope = self._envelope(content, checkpoint, history, code_facts)
        system_text = self._system_prompt(checkpoint)
        messages: list[BaseMessage] = [
            SystemMessage(content=system_text),
            HumanMessage(content=envelope),
        ]
        classifier_cfg = self._config.llm_classifier
        if observation is not None:
            observation.record_classifier_generation(
                input_payload=[
                    {"role": "system", "content": system_text},
                    {"role": "user", "content": envelope},
                ],
                model=classifier_cfg.model,
                params={
                    "temperature": classifier_cfg.temperature,
                    "structured_output_method": classifier_cfg.structured_output_method,
                },
            )

        # Detached from the parent runnable's callbacks: the agent's stream
        # never sees classifier tokens. The model's own ``llm.usage`` handler
        # is attached in its constructor and still fires.
        guard_run_config: RunnableConfig = {
            "callbacks": [],
            "tags": ["security_guard"],
            "run_name": f"guard-classifier-{checkpoint.value}",
        }
        model = assessment_model(checkpoint)
        chain = self._chains[model]
        for attempt in range(1, classifier_cfg.max_retries + 1):
            try:
                output = await chain.ainvoke(messages, config=guard_run_config)
            except openai.LengthFinishReasonError as exc:
                raise ClassifierFailureError(FAILURE_LENGTH) from exc
            raw = output.get("raw") if isinstance(output, dict) else None
            parsed = output.get("parsed") if isinstance(output, dict) else None
            if observation is not None:
                observation.update_generation(
                    raw_output=_raw_text(raw, parsed),
                    token_usage=extract_usage(raw) if raw is not None else None,
                )
            if isinstance(parsed, dict):
                try:
                    return ClassifierAnswer(
                        assessment=model.model_validate(parsed), attempts=attempt
                    )
                except ValidationError:
                    pass
            logger.warning(
                "classifier answer unparseable",
                checkpoint=checkpoint.value,
                attempt=attempt,
                max_attempts=classifier_cfg.max_retries,
            )
        raise ClassifierFailureError(FAILURE_UNPARSEABLE)


def _raw_text(raw: Any, parsed: Any) -> str | None:
    """What the model answered, for the Langfuse generation output."""
    if isinstance(parsed, dict):
        return json.dumps(parsed, ensure_ascii=False)
    if isinstance(raw, BaseModel) and hasattr(raw, "content"):
        return str(raw.content)
    return None
