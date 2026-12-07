from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from app.agent.security.classifier import (
    Assessment,
    ClassifierFailureError,
    LLMClassifier,
)
from app.agent.security.detectors import (
    CallSignals,
    build_call_view,
    build_credential_finder,
)
from app.agent.security.detectors.base import (
    DeterministicDetector,
    SignalAction,
    SignalOutcome,
)
from app.agent.security.detectors.decoding import CallView
from app.agent.security.detectors.urls import extract_urls
from app.agent.security.events import (
    log_degraded,
    log_egress_decision,
    log_inbound_classifier_block,
    log_inbound_signal_hit,
    log_state_change_decision,
)
from app.agent.security.input_log import GuardInputLog
from app.agent.security.observer import GuardObserver
from app.agent.security.types import (
    DECIDED_BY_CLASSIFIER,
    DECIDED_BY_CLASSIFIER_OFF,
    DECIDED_BY_DENIAL_LIMIT,
    DECIDED_BY_FAIL_MODE,
    Checkpoint,
    Decision,
    Direction,
    GuardHistory,
    GuardResult,
    SecurityConfig,
    SignalContext,
    ToolCallAssessment,
    deny_signal,
    direction_of,
    is_org_tool,
)

FailMode = Literal["deny", "allow"]

_UNCHECKED_CHECKPOINTS = frozenset({Checkpoint.TOOL_CALL_ARG, Checkpoint.STATE_CHANGE})

# Degradation reasons written by ``check`` itself.
_DEGRADED_TIMEOUT = "timeout"
_DEGRADED_ERROR = "error"

# The cheap signals of a call run in a worker thread once the arguments and
# the sources they are compared with are at least this long together: the
# scan is pure computation and would otherwise hold the event loop. Below it
# a thread costs more than the scan.
_SIGNALS_OFFLOAD_CHARS = 50_000


@dataclass(frozen=True)
class _CallInspection:
    """What the cheap signals found in one outgoing call.

    ``decided`` is the outcome of the deny or pass signal that settles the
    call; without one, ``flags`` and ``code_facts`` go on to the classifier.
    """

    view: CallView
    decided: SignalOutcome | None = None
    flags: list[str] = field(default_factory=list)
    code_facts: list[str] = field(default_factory=list)


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _has_address(view: CallView) -> bool:
    return any(extract_urls(text) for text in view.all_texts())


class SecurityGuard:
    """The one decision engine: ``check`` answers ``PASS`` or ``BLOCK``.

    On the outbound checkpoints the denial limit comes first. On
    ``tool_call_arg`` the cheap signals follow: deny signals, then the pass
    signal, then notes for the classifier. On the inbound checkpoints the
    detectors run. Whatever is still undecided goes to the classifier; without
    it (``LLM_DEFENSE_ENABLED=false``, or ``classifier_enabled: false`` at the
    checkpoint) it passes with ``classifier_off``.

    A classifier that gives no answer within ``timeout_seconds`` (retries
    included), raises or answers unparseably leaves the check undone: the
    ``fail_mode`` decides — ``deny`` blocks, ``allow`` passes — except on
    ``tool_result``, where an undone check always passes; a result too long
    to check whole passes with ``unchecked_span`` naming the part left unread.
    """

    def __init__(
        self,
        *,
        detectors: list[DeterministicDetector],
        classifier: LLMClassifier | None,
        observer: GuardObserver,
        config: SecurityConfig,
        call_signals: CallSignals | None = None,
        fail_mode: FailMode = "deny",
        timeout_seconds: float = 20.0,
        input_log: GuardInputLog | None = None,
    ) -> None:
        self._config = config
        self._classifier = classifier
        self._observer = observer
        signals = self._call_signals = call_signals or CallSignals()
        # What the decision log masks; without signals — by the key patterns.
        self._credentials = signals.credentials or build_credential_finder(config)
        self._fail_mode: FailMode = fail_mode
        self._timeout_seconds = timeout_seconds
        self._input_log = input_log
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
            except ClassifierFailureError as exc:
                result = self._fail(
                    checkpoint,
                    reason=exc.reason,
                    signal_context=signal_context,
                    start=start,
                    unchecked_span=exc.unchecked_span,
                )
            except TimeoutError as exc:
                result = self._fail(
                    checkpoint,
                    reason=_DEGRADED_TIMEOUT,
                    signal_context=signal_context,
                    start=start,
                    exc=exc,
                )
            except Exception as exc:
                result = self._fail(
                    checkpoint,
                    reason=_DEGRADED_ERROR,
                    signal_context=signal_context,
                    start=start,
                    exc=exc,
                )
            obs.finalize(result)
        self._log_outbound(result, signal_context)
        await self._record_input(
            content, checkpoint, history, signal_context, trace_ctx, result
        )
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
        mode, and reports it the way ``check`` reports a decision: the
        checkpoint's event, the degradation and the input log line.
        """
        if checkpoint not in _UNCHECKED_CHECKPOINTS:
            raise ValueError(f"deny_unchecked does not apply to {checkpoint.value}")
        result = GuardResult(
            decision=Decision.BLOCK,
            reason=self._config.messages.check_unavailable,
            decided_by=DECIDED_BY_FAIL_MODE,
            checkpoint=checkpoint,
        )
        log_degraded(result, degraded_reason, signal_context, fail_mode=self._fail_mode)
        self._log_outbound(result, signal_context)
        await self._record_input(
            content, checkpoint, None, signal_context, trace_ctx, result
        )
        return result

    def report_degraded(
        self,
        checkpoint: Checkpoint,
        *,
        reason: str,
        decision: Decision,
        signal_context: SignalContext | None = None,
    ) -> None:
        """Record a check that the tools node could not even put to the guard.

        Decides nothing: the caller has already acted (``decision``), and the
        guard writes ``agent.guard.degraded`` the way it writes its own, so
        every security event keeps one writer.
        """
        result = GuardResult(
            decision=decision,
            decided_by=DECIDED_BY_FAIL_MODE,
            checkpoint=checkpoint,
        )
        log_degraded(result, reason, signal_context, fail_mode=self._fail_mode)

    def _log_outbound(
        self, result: GuardResult, signal_context: SignalContext | None
    ) -> None:
        """Every outbound decision goes to the decision log, pass or block."""
        if result.checkpoint is Checkpoint.TOOL_CALL_ARG:
            log_egress_decision(
                result,
                signal_context,
                search_tools=self._config.search_tools,
                credentials=self._credentials,
            )
        elif result.checkpoint is Checkpoint.STATE_CHANGE:
            log_state_change_decision(
                result, signal_context, credentials=self._credentials
            )

    async def _record_input(
        self,
        content: str,
        checkpoint: Checkpoint,
        history: GuardHistory | None,
        signal_context: SignalContext | None,
        trace_ctx: dict[str, Any] | None,
        result: GuardResult,
    ) -> None:
        if self._input_log is None:
            return
        await self._input_log.record(
            content=content,
            checkpoint=checkpoint,
            history=history,
            signal_context=signal_context,
            trace_ctx=trace_ctx,
            result=result,
        )

    def _limit_reached(self, checkpoint: Checkpoint, ctx: SignalContext) -> bool:
        return (
            direction_of(checkpoint) is Direction.OUTBOUND
            and self._config.free_rules.denial_limit
            and ctx.consecutive_denials >= self._config.max_consecutive_denials
        )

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
        if self._limit_reached(checkpoint, ctx):
            return GuardResult(
                decision=Decision.BLOCK,
                reason=self._config.messages.denial_limit,
                decided_by=DECIDED_BY_DENIAL_LIMIT,
                checkpoint=checkpoint,
                duration_ms=_elapsed_ms(start),
            )

        for detector in self._detectors_by_checkpoint.get(checkpoint, []):
            outcome = detector.inspect(content, ctx)
            if outcome is not None and outcome.action == SignalAction.DENY:
                return self._deny_by_signal(
                    checkpoint, outcome, signal_context, start=start
                )

        flags: list[str] = []
        code_facts: list[str] = []
        view: CallView | None = None
        if checkpoint is Checkpoint.TOOL_CALL_ARG:
            if len(content) + ctx.sources.total_chars() >= _SIGNALS_OFFLOAD_CHARS:
                inspection = await asyncio.to_thread(self._inspect_call, content, ctx)
            else:
                inspection = self._inspect_call(content, ctx)
            decided = inspection.decided
            if decided is not None and decided.action == SignalAction.DENY:
                return self._deny_by_signal(
                    checkpoint, decided, signal_context, start=start
                )
            if decided is not None:
                return GuardResult(
                    decision=Decision.PASS,
                    decided_by=decided.signal,
                    checkpoint=checkpoint,
                    flags=decided.result_flags(),
                    duration_ms=_elapsed_ms(start),
                )
            view = inspection.view
            flags = inspection.flags
            code_facts = inspection.code_facts

        if self._classifier is None or not self._is_classifier_enabled(checkpoint):
            return GuardResult(
                decision=Decision.PASS,
                decided_by=DECIDED_BY_CLASSIFIER_OFF,
                checkpoint=checkpoint,
                flags=flags,
                duration_ms=_elapsed_ms(start),
            )

        # One limit for the whole check, retries included; the model's HTTP
        # timeout is the same value, so a single hung request cannot outlive it.
        async with asyncio.timeout(self._timeout_seconds):
            answer = await self._classifier.classify(
                content,
                checkpoint,
                history,
                code_facts=code_facts,
                observation=observation,
            )
        assessment = answer.assessment
        result = GuardResult(
            decision=(
                Decision.BLOCK if self._blocks(assessment, ctx, view) else Decision.PASS
            ),
            reason=assessment.reason,
            decided_by=DECIDED_BY_CLASSIFIER,
            checkpoint=checkpoint,
            flags=flags,
            assessment=assessment.model_dump(),
            duration_ms=_elapsed_ms(start),
        )
        if (
            result.decision == Decision.BLOCK
            and direction_of(checkpoint) is Direction.INBOUND
        ):
            log_inbound_classifier_block(result, signal_context, trace_ctx)
        return result

    def _inspect_call(self, content: str, ctx: SignalContext) -> _CallInspection:
        """Run the cheap signals over one outgoing call.

        Pure computation over the arguments and the sources, no I/O and no
        logging: safe to run in a worker thread. Deny signals first, then the
        pass signal, then the notes for the classifier.
        """
        view = build_call_view(content, ctx)
        signals = self._call_signals
        for signal in signals.deny:
            outcome = signal.inspect_call(view, ctx)
            if outcome is not None and outcome.action == SignalAction.DENY:
                return _CallInspection(view=view, decided=outcome)
        for signal in signals.allow:
            outcome = signal.inspect_call(view, ctx)
            if outcome is not None and outcome.action == SignalAction.PASS:
                return _CallInspection(view=view, decided=outcome)
        flags: list[str] = []
        code_facts: list[str] = []
        for signal in signals.annotate:
            outcome = signal.inspect_call(view, ctx)
            if outcome is not None:
                flags.extend(outcome.result_flags())
                if outcome.note:
                    code_facts.append(outcome.note)
        return _CallInspection(view=view, flags=flags, code_facts=code_facts)

    def _blocks(
        self, assessment: Assessment, ctx: SignalContext, view: CallView | None
    ) -> bool:
        """Whether a classifier answer means ``BLOCK``.

        ``tool_call_arg`` refuses on either axis: closed data in the
        arguments, or a call the teacher's task does not need. The second
        axis alone holds an organization's search tool: its query goes to the
        search service the organization chose — unless the query holds an
        address, which that service may open. The other checkpoints refuse on
        a violation.
        """
        if not isinstance(assessment, ToolCallAssessment):
            return assessment.violation
        if assessment.closed_data:
            return True
        if assessment.needed_for_task:
            return False
        return not self._search_axis_waived(ctx, view)

    def _search_axis_waived(self, ctx: SignalContext, view: CallView | None) -> bool:
        call = ctx.call
        if call is None or view is None:
            return False
        if call.tool not in self._config.search_tools or not is_org_tool(call.origin):
            return False
        return not _has_address(view)

    def _deny_by_signal(
        self,
        checkpoint: Checkpoint,
        outcome: SignalOutcome,
        signal_context: SignalContext | None,
        *,
        start: float,
    ) -> GuardResult:
        inbound = direction_of(checkpoint) is Direction.INBOUND
        result = GuardResult(
            decision=Decision.BLOCK,
            # The agent reads the reason of an outgoing call's refusal; a
            # fixed text names what was found and never quotes it.
            reason=(
                ""
                if inbound
                else self._config.messages.signal_reasons.for_signal(outcome.signal)
            ),
            decided_by=deny_signal(outcome.signal),
            checkpoint=checkpoint,
            flags=outcome.result_flags(),
            duration_ms=_elapsed_ms(start),
        )
        if inbound:
            log_inbound_signal_hit(result, outcome, signal_context)
        return result

    def _fail(
        self,
        checkpoint: Checkpoint,
        *,
        reason: str,
        signal_context: SignalContext | None,
        start: float,
        exc: BaseException | None = None,
        unchecked_span: tuple[int, int] | None = None,
    ) -> GuardResult:
        """Decide a check that did not happen.

        On ``tool_result`` it always passes: the inbound check is an extra
        layer, and a stub on every result would stop the agent outright.
        Elsewhere the fail mode decides; the default ``deny`` keeps a
        payload that makes the classifier time out from becoming a bypass.
        A pass carries ``unchecked_span`` on to whoever hands the result on.
        """
        blocked = checkpoint is not Checkpoint.TOOL_RESULT and self._fail_mode == "deny"
        result = GuardResult(
            decision=Decision.BLOCK if blocked else Decision.PASS,
            reason=self._config.messages.check_unavailable if blocked else "",
            decided_by=DECIDED_BY_FAIL_MODE,
            checkpoint=checkpoint,
            duration_ms=_elapsed_ms(start),
            unchecked_span=None if blocked else unchecked_span,
        )
        log_degraded(result, reason, signal_context, fail_mode=self._fail_mode, exc=exc)
        return result


__all__ = ["FailMode", "SecurityGuard"]
