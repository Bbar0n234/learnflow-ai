from __future__ import annotations

import asyncio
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

from app.agent.security.content import (
    build_envelope,
    inbound_windows,
    split_call_content,
    unchecked_span,
)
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
FAILURE_PARTIALLY_CHECKED = "content_partially_checked"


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
    """The classifier gave no usable answer; ``reason`` names why.

    ``unchecked_span`` comes with ``content_partially_checked``: the offsets
    of the part of the content no request covered.
    """

    def __init__(
        self, reason: str, *, unchecked_span: tuple[int, int] | None = None
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.unchecked_span = unchecked_span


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

    def _history_section(self, history: GuardHistory | None) -> str:
        if history is None:
            return ""
        return format_for_classifier(history, self._config.classifier_history_chars)

    def _outbound_envelope(
        self,
        content: str,
        history: GuardHistory | None,
        code_facts: Sequence[str],
    ) -> str:
        # Never cut: closed data in a retelling hides in the middle of a
        # long argument. Too long to check whole means no check.
        checked_size = len(content) + sum(len(fact) for fact in code_facts)
        if checked_size > self._config.classifier_max_outbound_chars:
            raise ClassifierFailureError(FAILURE_CONTENT_TOO_LONG)
        # The origin line is the code's own; the rest of a rendered call is
        # written by the tool's author and the agent and stays under check.
        origin, checked = split_call_content(content)
        facts = [origin, *code_facts] if origin is not None else list(code_facts)
        return build_envelope(
            checked,
            nonce=secrets.token_hex(8),
            history_section=self._history_section(history),
            code_facts=facts,
        )

    def _inbound_envelopes(
        self,
        content: str,
        checkpoint: Checkpoint,
        history: GuardHistory | None,
        code_facts: Sequence[str],
    ) -> tuple[list[str], bool]:
        """One envelope per window of the content, and whether they cover it whole.

        Long incoming text is never shortened for the classifier: the agent
        reads all of it, so all of it is checked, window by window. A tool
        definition too long for the allowed windows is not checked at all —
        the agent would read it on every turn, and a partly checked
        definition must not pass for a checked one.
        """
        windows, whole = inbound_windows(
            content,
            size=self._config.classifier_content_chars,
            overlap=self._config.classifier_window_overlap_chars,
            max_windows=self._config.classifier_max_inbound_windows,
        )
        if not whole and checkpoint is Checkpoint.MCP_METADATA:
            raise ClassifierFailureError(FAILURE_CONTENT_TOO_LONG)
        history_section = self._history_section(history)
        envelopes: list[str] = []
        for number, window in enumerate(windows, start=1):
            facts = list(code_facts)
            if len(windows) > 1:
                facts.append(
                    f"The checked content is fragment {number} of {len(windows)}"
                    " of one longer text; each fragment is checked separately."
                )
            envelopes.append(
                build_envelope(
                    window,
                    nonce=secrets.token_hex(8),
                    history_section=history_section,
                    code_facts=facts,
                )
            )
        return envelopes, whole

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

        Outgoing content goes in one request. Incoming content longer than
        one window goes in several at once; a violation in any window is the
        answer. Raises ``ClassifierFailureError`` when no usable answer came
        back, when the content is too long to check, or when the windows did
        not cover it whole and found nothing in what they covered — then the
        error names the part left unread; any other exception of the model
        call propagates. The overall time limit is the caller's.
        """
        whole = True
        if direction_of(checkpoint) is Direction.OUTBOUND:
            envelopes = [self._outbound_envelope(content, history, code_facts)]
        else:
            envelopes, whole = self._inbound_envelopes(
                content, checkpoint, history, code_facts
            )
        system_text = self._system_prompt(checkpoint)
        classifier_cfg = self._config.llm_classifier
        if observation is not None:
            observation.record_classifier_generation(
                input_payload=[
                    {"role": "system", "content": system_text},
                    *({"role": "user", "content": env} for env in envelopes),
                ],
                model=classifier_cfg.model,
                params={
                    "temperature": classifier_cfg.temperature,
                    "structured_output_method": classifier_cfg.structured_output_method,
                },
            )
        generation = _GenerationLog(observation, requests=len(envelopes))
        if len(envelopes) == 1:
            answer = await self._ask(
                system_text, envelopes[0], checkpoint, 0, generation
            )
        else:
            logger.info(
                "classifier content checked in windows",
                checkpoint=checkpoint.value,
                content_chars=len(content),
                windows=len(envelopes),
                covered_whole=whole,
            )
            answer = await self._ask_windows(
                system_text, envelopes, checkpoint, generation
            )
        if not whole and not _violates(answer.assessment):
            # Nothing found in what was read, and not all of it was read:
            # the caller learns which part nobody looked at.
            raise ClassifierFailureError(
                FAILURE_PARTIALLY_CHECKED,
                unchecked_span=unchecked_span(
                    len(content),
                    size=self._config.classifier_content_chars,
                    overlap=self._config.classifier_window_overlap_chars,
                    max_windows=self._config.classifier_max_inbound_windows,
                ),
            )
        return answer

    async def _ask_windows(
        self,
        system_text: str,
        envelopes: Sequence[str],
        checkpoint: Checkpoint,
        generation: _GenerationLog,
    ) -> ClassifierAnswer:
        """Ask about every window at once; the first violation found decides.

        A window whose request failed does not stop the others: a violation
        in any of them still blocks. With no violation, one failed window
        leaves the whole check undone, and its failure is raised.
        """
        tasks = [
            asyncio.create_task(
                self._ask(system_text, envelope, checkpoint, index, generation)
            )
            for index, envelope in enumerate(envelopes)
        ]
        answers: list[ClassifierAnswer] = []
        failure: Exception | None = None
        try:
            for finished in asyncio.as_completed(tasks):
                try:
                    answer = await finished
                except Exception as exc:
                    failure = failure or exc
                    continue
                if _violates(answer.assessment):
                    return answer
                answers.append(answer)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if failure is not None:
            raise failure
        return ClassifierAnswer(
            assessment=answers[0].assessment,
            attempts=max(answer.attempts for answer in answers),
        )

    async def _ask(
        self,
        system_text: str,
        envelope: str,
        checkpoint: Checkpoint,
        index: int,
        generation: _GenerationLog,
    ) -> ClassifierAnswer:
        """One request: the frame and one envelope, retried while unparseable."""
        messages: list[BaseMessage] = [
            SystemMessage(content=system_text),
            HumanMessage(content=envelope),
        ]
        # Detached from the parent runnable's callbacks: the agent's stream
        # never sees classifier tokens. The model's own ``llm.usage`` handler
        # is attached in its constructor and still fires.
        guard_run_config: RunnableConfig = {
            "callbacks": [],
            "tags": ["security_guard"],
            "run_name": f"guard-classifier-{checkpoint.value}",
        }
        max_attempts = self._config.llm_classifier.max_retries
        model = assessment_model(checkpoint)
        chain = self._chains[model]
        for attempt in range(1, max_attempts + 1):
            try:
                output = await chain.ainvoke(messages, config=guard_run_config)
            except openai.LengthFinishReasonError as exc:
                raise ClassifierFailureError(FAILURE_LENGTH) from exc
            raw = output.get("raw") if isinstance(output, dict) else None
            parsed = output.get("parsed") if isinstance(output, dict) else None
            generation.update(
                index,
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
                max_attempts=max_attempts,
            )
        raise ClassifierFailureError(FAILURE_UNPARSEABLE)


def _violates(assessment: Assessment) -> bool:
    """Whether the answer of an inbound window names a violation."""
    return isinstance(assessment, ViolationAssessment) and assessment.violation


class _GenerationLog:
    """The one Langfuse generation of a check, however many requests it took.

    A single request reports its answer and usage as they are. Several
    windows report the list of their latest answers and the sum of their
    usage.
    """

    def __init__(self, observation: ObservationHandle | None, *, requests: int) -> None:
        self._observation = observation
        self._outputs: list[str | None] = [None] * requests
        self._usage: list[dict[str, Any] | None] = [None] * requests

    def update(
        self,
        index: int,
        *,
        raw_output: str | None,
        token_usage: dict[str, Any] | None,
    ) -> None:
        if self._observation is None:
            return
        self._outputs[index] = raw_output
        self._usage[index] = token_usage
        if len(self._outputs) == 1:
            self._observation.update_generation(
                raw_output=raw_output, token_usage=token_usage
            )
            return
        self._observation.update_generation(
            raw_output=json.dumps(self._outputs, ensure_ascii=False),
            token_usage=_sum_usage(self._usage),
        )


def _add_usage(total: dict[str, Any], usage: dict[str, Any]) -> None:
    for key, value in usage.items():
        if isinstance(value, dict):
            nested = total.setdefault(key, {})
            if isinstance(nested, dict):
                _add_usage(nested, value)
        elif isinstance(value, int | float) and not isinstance(value, bool):
            current = total.get(key, 0)
            if isinstance(current, int | float):
                total[key] = current + value


def _sum_usage(usages: Sequence[dict[str, Any] | None]) -> dict[str, Any] | None:
    """Token counts of several requests added up, nested details included."""
    total: dict[str, Any] = {}
    for usage in usages:
        if usage:
            _add_usage(total, usage)
    return total or None


def _raw_text(raw: Any, parsed: Any) -> str | None:
    """What the model answered, for the Langfuse generation output."""
    if isinstance(parsed, dict):
        return json.dumps(parsed, ensure_ascii=False)
    if isinstance(raw, BaseModel) and hasattr(raw, "content"):
        return str(raw.content)
    return None
