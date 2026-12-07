from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel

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
    """One detector's answer. ``signal`` names it in ``flags`` and ``decided_by``."""

    signal: str
    action: SignalAction
    detail: dict[str, Any] = {}
    note: str = ""


class DeterministicDetector(Protocol):
    name: str
    applies_to: frozenset[Checkpoint]

    def inspect(self, content: str, ctx: SignalContext) -> SignalOutcome | None: ...
