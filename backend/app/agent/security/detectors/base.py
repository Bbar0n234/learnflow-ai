from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel

from app.agent.security.detectors.decoding import CallView
from app.agent.security.types import Checkpoint, SignalContext


class SignalAction(StrEnum):
    """What a detector says about the content it inspected.

    ``DENY`` decides ``BLOCK`` without the classifier, ``PASS`` decides
    ``PASS`` without it, ``ANNOTATE`` decides nothing and leaves a note for
    the classifier.
    """

    DENY = "deny"
    PASS = "pass"
    ANNOTATE = "annotate"


class SignalOutcome(BaseModel):
    """One detector's answer. ``signal`` names it in ``flags`` and ``decided_by``.

    ``flags`` lists what the outcome adds to ``GuardResult.flags`` when that
    differs from the signal name (``provenance:<source>``, or nothing at
    all); ``None`` means ``[signal]``. ``note`` is a fact for the classifier.
    """

    signal: str
    action: SignalAction
    detail: dict[str, Any] = {}
    note: str = ""
    flags: list[str] | None = None

    def result_flags(self) -> list[str]:
        return [self.signal] if self.flags is None else list(self.flags)


class DeterministicDetector(Protocol):
    name: str
    applies_to: frozenset[Checkpoint]

    def inspect(self, content: str, ctx: SignalContext) -> SignalOutcome | None: ...


class CallSignal(Protocol):
    """A cheap signal on an outgoing tool call (``tool_call_arg`` only).

    It reads the call through a :class:`CallView` built once per check, so the
    decoded text is the same for every signal and for the classifier.
    """

    name: str

    def inspect_call(
        self, view: CallView, ctx: SignalContext
    ) -> SignalOutcome | None: ...
