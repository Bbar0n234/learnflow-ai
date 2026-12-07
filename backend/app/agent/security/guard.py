from __future__ import annotations

import time
from typing import Any

import structlog
from siem_contracts import (
    AGENT_GUARD_DEGRADED,
    AGENT_GUARD_INPUT_CLASSIFIER_INJECTION,
    AGENT_GUARD_INPUT_DETERMINISTIC_HIT,
)

from app.agent.security.classifier import ClassifierUnparseableError, LLMClassifier
from app.agent.security.detectors.base import (
    DeterministicDetector,
    SignalAction,
    SignalOutcome,
)
from app.agent.security.observer import GuardObserver
from app.agent.security.types import (
    DECIDED_BY_CLASSIFIER,
    DECIDED_BY_CLASSIFIER_OFF,
    DECIDED_BY_FAIL_MODE,
    Checkpoint,
    Decision,
    GuardHistory,
    GuardResult,
    SecurityConfig,
    SignalContext,
    deny_signal,
)

logger = structlog.get_logger()

_UNCHECKED_CHECKPOINTS = frozenset({Checkpoint.TOOL_CALL_ARG, Checkpoint.STATE_CHANGE})


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _subject_fields(signal_context: SignalContext | None) -> dict[str, Any]:
    """Which tool and server a decision is about, for the SIEM event."""
    if signal_context is None:
        return {"tool": None}
    if signal_context.call is not None:
        call = signal_context.call
        return {
            "tool": call.tool,
            "tool_call_id": call.tool_call_id,
            "in_subagent": call.in_subagent,
            "server_id": call.origin.server_id if call.origin else None,
            "server": call.origin.server if call.origin else None,
        }
    if signal_context.mcp_tool is not None:
        ref = signal_context.mcp_tool
        return {"tool": ref.tool, "server_id": ref.server_id, "server": ref.server}
    return {"tool": None}


class SecurityGuard:
    """The one decision engine: ``check`` answers ``PASS`` or ``BLOCK``.

    The classifier is optional: without it (``LLM_DEFENSE_ENABLED=false``)
    whatever the detectors did not decide passes with ``classifier_off``.
    """

    def __init__(
        self,
        *,
        detectors: list[DeterministicDetector],
        classifier: LLMClassifier | None,
        observer: GuardObserver,
        config: SecurityConfig,
    ) -> None:
        self._config = config
        self._classifier = classifier
        self._observer = observer
        self._detectors_by_checkpoint = self._build_registry(detectors)

    @staticmethod
    def _build_registry(
        detectors: list[DeterministicDetector],
    ) -> dict[Checkpoint, list[DeterministicDetector]]:
        registry: dict[Checkpoint, list[DeterministicDetector]] = {
            cp: [] for cp in Checkpoint
        }
        for d in detectors:
            for cp in d.applies_to:
                registry[cp].append(d)
        return registry

    def _is_classifier_enabled(self, checkpoint: Checkpoint) -> bool:
        cfg = self._config.checkpoints.get(checkpoint)
        if cfg is None:
            return True
        return cfg.classifier_enabled

    async def check(
        self,
        content: str,
        checkpoint: Checkpoint,
        *,
        history: GuardHistory | None = None,
        signal_context: SignalContext | None = None,
        trace_ctx: dict[str, Any] | None = None,
    ) -> GuardResult:
        """Decide on one piece of content. Never raises: a failure is a result."""
        start = time.monotonic()
        async with self._observer.observe(
            checkpoint, content, trace_ctx=trace_ctx
        ) as obs:
            try:
                result = await self._decide(
                    content,
                    checkpoint,
                    history=history,
                    signal_context=signal_context,
                    trace_ctx=trace_ctx,
                    start=start,
                    observation=obs,
                )
            except Exception as exc:
                result = self._fail(
                    checkpoint,
                    reason=(
                        "unparseable"
                        if isinstance(exc, ClassifierUnparseableError)
                        else "error"
                    ),
                    signal_context=signal_context,
                    start=start,
                    exc=exc,
                )
            obs.finalize(result)
            return result

    async def deny_unchecked(
        self,
        content: str,
        checkpoint: Checkpoint,
        *,
        degraded_reason: str,
        signal_context: SignalContext | None = None,
        trace_ctx: dict[str, Any] | None = None,
    ) -> GuardResult:
        """Record a denial decided without a check (e.g. an unsplittable batch).

        Decides nothing: always ``BLOCK`` with ``fail_mode``, whatever the fail
        mode, and reports the degradation the same way ``check`` does.
        """
        if checkpoint not in _UNCHECKED_CHECKPOINTS:
            raise ValueError(f"deny_unchecked does not apply to {checkpoint.value}")
        result = GuardResult(
            decision=Decision.BLOCK,
            reason=self._config.messages.check_unavailable,
            decided_by=DECIDED_BY_FAIL_MODE,
            checkpoint=checkpoint,
        )
        self._log_degraded(result, degraded_reason, signal_context)
        return result

    async def _decide(
        self,
        content: str,
        checkpoint: Checkpoint,
        *,
        history: GuardHistory | None,
        signal_context: SignalContext | None,
        trace_ctx: dict[str, Any] | None,
        start: float,
        observation: Any,
    ) -> GuardResult:
        ctx = signal_context or SignalContext()
        for detector in self._detectors_by_checkpoint.get(checkpoint, []):
            outcome = detector.inspect(content, ctx)
            if outcome is not None and outcome.action == SignalAction.DENY:
                return self._deny_by_signal(
                    checkpoint, outcome, signal_context, start=start
                )

        if self._classifier is None or not self._is_classifier_enabled(checkpoint):
            return GuardResult(
                decision=Decision.PASS,
                decided_by=DECIDED_BY_CLASSIFIER_OFF,
                checkpoint=checkpoint,
                duration_ms=_elapsed_ms(start),
            )

        answer = await self._classifier.classify(
            content, checkpoint, history, observation=observation
        )
        result = GuardResult(
            decision=Decision.BLOCK if answer.violation else Decision.PASS,
            reason=answer.reasoning or "",
            decided_by=DECIDED_BY_CLASSIFIER,
            checkpoint=checkpoint,
            assessment={"label": answer.label, "retries": answer.retries},
            duration_ms=_elapsed_ms(start),
        )
        if result.decision == Decision.BLOCK and checkpoint in (
            Checkpoint.TOOL_RESULT,
            Checkpoint.MCP_METADATA,
        ):
            logger.warning(
                "security hit (classifier)",
                security_event=True,
                event_type=AGENT_GUARD_INPUT_CLASSIFIER_INJECTION,
                severity="critical",
                metadata={
                    "checkpoint": checkpoint.value,
                    "decision": result.decision.value,
                    "decided_by": result.decided_by,
                    "reason": result.reason,
                    "scope": (trace_ctx or {}).get("scope"),
                    "duration_ms": result.duration_ms,
                    **_subject_fields(signal_context),
                },
            )
        return result

    def _deny_by_signal(
        self,
        checkpoint: Checkpoint,
        outcome: SignalOutcome,
        signal_context: SignalContext | None,
        *,
        start: float,
    ) -> GuardResult:
        result = GuardResult(
            decision=Decision.BLOCK,
            decided_by=deny_signal(outcome.signal),
            checkpoint=checkpoint,
            flags=[outcome.signal],
            duration_ms=_elapsed_ms(start),
        )
        logger.warning(
            "security hit (deterministic)",
            security_event=True,
            event_type=AGENT_GUARD_INPUT_DETERMINISTIC_HIT,
            severity="critical",
            metadata={
                "checkpoint": checkpoint.value,
                "decision": result.decision.value,
                "decided_by": result.decided_by,
                "signal": outcome.signal,
                **outcome.detail,
                **_subject_fields(signal_context),
            },
        )
        return result

    def _fail(
        self,
        checkpoint: Checkpoint,
        *,
        reason: str,
        signal_context: SignalContext | None,
        start: float,
        exc: BaseException,
    ) -> GuardResult:
        # Transitional: a check that did not happen passes on every checkpoint.
        result = GuardResult(
            decision=Decision.PASS,
            decided_by=DECIDED_BY_FAIL_MODE,
            checkpoint=checkpoint,
            duration_ms=_elapsed_ms(start),
        )
        self._log_degraded(result, reason, signal_context, exc=exc)
        return result

    @staticmethod
    def _log_degraded(
        result: GuardResult,
        reason: str,
        signal_context: SignalContext | None,
        *,
        exc: BaseException | None = None,
    ) -> None:
        logger.error(
            "security check degraded",
            security_event=True,
            event_type=AGENT_GUARD_DEGRADED,
            severity="critical",
            metadata={
                "checkpoint": result.checkpoint.value,
                "decision": result.decision.value,
                "decided_by": result.decided_by,
                "reason": reason,
                "tool": _subject_fields(signal_context)["tool"],
            },
            exc_info=exc,
        )


__all__ = ["SecurityGuard"]
