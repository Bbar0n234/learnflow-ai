from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

import structlog
from langchain_core.messages import BaseMessage
from siem_contracts import (
    AGENT_GUARD_DEGRADED,
    AGENT_GUARD_INPUT_CLASSIFIER_INJECTION,
    AGENT_GUARD_INPUT_DETERMINISTIC_HIT,
)

from app.agent.security.classifier import LLMClassifier
from app.agent.security.detectors.base import DeterministicDetector
from app.agent.security.observer import GuardObserver
from app.agent.security.types import (
    Checkpoint,
    DetectionLayer,
    Direction,
    GuardResult,
    SecurityConfig,
    Verdict,
    direction_of,
)

logger = structlog.get_logger()


class SecurityGuard:
    def __init__(
        self,
        *,
        detectors: list[DeterministicDetector],
        classifier: LLMClassifier,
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
        history: Sequence[BaseMessage] | None = None,
        trace_ctx: dict[str, Any] | None = None,
    ) -> GuardResult:
        direction = direction_of(checkpoint)
        start = time.monotonic()

        async with self._observer.observe(
            checkpoint, content, trace_ctx=trace_ctx
        ) as obs:
            # 1. Deterministic detectors (short-circuit on first hit)
            for detector in self._detectors_by_checkpoint.get(checkpoint, []):
                hit = detector.inspect(content, {})
                if hit is not None:
                    duration_ms = int((time.monotonic() - start) * 1000)
                    logger.warning(
                        "security hit (deterministic)",
                        security_event=True,
                        event_type=AGENT_GUARD_INPUT_DETERMINISTIC_HIT,
                        severity="critical",
                        metadata={
                            "checkpoint": checkpoint.value,
                            "detection_layer": hit.layer.value,
                            "detector": detector.name,
                            "verdict": "injection",
                            **hit.details,
                        },
                    )
                    result = GuardResult(
                        verdict=Verdict.INJECTION,
                        checkpoint=checkpoint,
                        direction=direction,
                        detection_layer=hit.layer,
                        details=hit.details,
                        duration_ms=duration_ms,
                    )
                    obs.finalize(result)
                    return result

            # 2. Classifier disabled for this checkpoint
            if not self._is_classifier_enabled(checkpoint):
                result = GuardResult(
                    verdict=Verdict.CLEAN,
                    checkpoint=checkpoint,
                    direction=direction,
                    detection_layer=None,
                    details=None,
                    duration_ms=int((time.monotonic() - start) * 1000),
                )
                obs.finalize(result)
                return result

            # 3. LLM classifier with retry + graceful degradation
            try:
                classifier_result = await self._classifier.classify(
                    content, checkpoint, history, observation=obs
                )
            except Exception:
                duration_ms = int((time.monotonic() - start) * 1000)
                logger.error(
                    "guard llm failed, degrading to CLEAN",
                    security_event=True,
                    event_type=AGENT_GUARD_DEGRADED,
                    severity="critical",
                    metadata={
                        "checkpoint": checkpoint.value,
                        "direction": direction.value,
                        "detection_layer": DetectionLayer.GRACEFUL_DEGRADATION.value,
                        "verdict": "clean",
                    },
                    exc_info=True,
                )
                result = GuardResult(
                    verdict=Verdict.CLEAN,
                    checkpoint=checkpoint,
                    direction=direction,
                    detection_layer=DetectionLayer.GRACEFUL_DEGRADATION,
                    details={"reason": "llm_failure"},
                    duration_ms=duration_ms,
                )
                obs.finalize(result)
                return result

            duration_ms = int((time.monotonic() - start) * 1000)

            # Road 2: retries exhausted → degradation is observable (F-AGT-04 / D-ERR-6)
            if classifier_result.degraded:
                logger.warning(
                    "guard classifier degraded, falling back to CLEAN",
                    security_event=True,
                    event_type=AGENT_GUARD_DEGRADED,
                    severity="critical",
                    metadata={
                        "checkpoint": checkpoint.value,
                        "direction": direction.value,
                        "detection_layer": DetectionLayer.GRACEFUL_DEGRADATION.value,
                        "verdict": "clean",
                    },
                )
                result = GuardResult(
                    verdict=Verdict.CLEAN,
                    checkpoint=checkpoint,
                    direction=direction,
                    detection_layer=DetectionLayer.GRACEFUL_DEGRADATION,
                    details={"reason": "retries_exhausted"},
                    duration_ms=duration_ms,
                )
                obs.finalize(result)
                return result

            details: dict[str, Any] = {
                "reasoning": classifier_result.reasoning,
                "retries": classifier_result.retries,
            }
            result = GuardResult(
                verdict=classifier_result.verdict,
                checkpoint=checkpoint,
                direction=direction,
                detection_layer=DetectionLayer.LLM_CLASSIFIER,
                details=details,
                duration_ms=duration_ms,
            )

            if classifier_result.verdict == Verdict.INJECTION:
                logger.warning(
                    "security hit (classifier)",
                    security_event=True,
                    event_type=AGENT_GUARD_INPUT_CLASSIFIER_INJECTION,
                    severity="critical",
                    metadata={
                        "checkpoint": checkpoint.value,
                        "detection_layer": DetectionLayer.LLM_CLASSIFIER.value,
                        "verdict": "injection",
                        "retries": classifier_result.retries,
                    },
                )
            obs.finalize(result)
            return result


__all__ = ["SecurityGuard", "Direction"]
