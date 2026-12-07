"""Opaque content in an outgoing call: encoded or random-looking strings.

Decides nothing. Commit hashes, document identifiers and signed links are
ordinary arguments, and a hard refusal would stop ordinary work; the
classifier gets a note and the decoded text instead. The note states only
what the code found; the decoded text is the argument author's and travels
attached to the note, to be shown to the classifier as data.
"""

from __future__ import annotations

import math
import re
from collections import Counter

from app.agent.security.content import DecodedData, attach_decoded, quote_line
from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import BASE64_RUN, HEX_RUN, CallView
from app.agent.security.types import SignalContext

OPAQUE_CONTENT_SIGNAL = "opaque_content"

_SEGMENT_SEPARATORS = re.compile(r"[\s/?&=#:;,.]+")


def shannon_entropy(text: str) -> float:
    """Shannon entropy of ``text`` in bits per character."""
    if not text:
        return 0.0
    counts = Counter(text)
    total = len(text)
    return -sum(n / total * math.log2(n / total) for n in counts.values())


def _label(path: str) -> str:
    # The path is made of argument names, which the agent writes.
    return f"argument {quote_line(path)}" if path else "the checked content"


class OpaqueContentSignal:
    def __init__(
        self, *, min_chars: int, entropy_bits: float, entropy_min_chars: int
    ) -> None:
        self.name = OPAQUE_CONTENT_SIGNAL
        self._min_chars = min_chars
        self._entropy_bits = entropy_bits
        self._entropy_min_chars = entropy_min_chars

    def _opaque_kind(self, text: str) -> str | None:
        if any(len(m.group()) >= self._min_chars for m in HEX_RUN.finditer(text)):
            return "a hex string"
        if any(len(m.group()) >= self._min_chars for m in BASE64_RUN.finditer(text)):
            return "a base64-like string"
        for segment in _SEGMENT_SEPARATORS.split(text):
            if (
                len(segment) >= self._entropy_min_chars
                and shannon_entropy(segment) >= self._entropy_bits
            ):
                return "a high-entropy segment"
        return None

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        opaque = [
            f"{_label(value.path)} holds {kind}."
            for value in view.values
            if not value.is_key and (kind := self._opaque_kind(value.text)) is not None
        ]
        decoded = [
            DecodedData(path=d.path, encoding=d.encoding, text=d.text)
            for d in view.decoded
        ]
        if not opaque and not decoded:
            return None
        # Percent-decoding alone is how addresses are written, not a sign of
        # hiding: the decoded text still reaches the classifier, without a flag.
        flagged = bool(opaque) or any(d.encoding != "percent" for d in view.decoded)
        header = (
            "Opaque content in the arguments; judge decoded text as if it were"
            " written plainly:"
            if flagged
            else "Percent-encoded text in the arguments, decoded:"
        )
        return SignalOutcome(
            signal=OPAQUE_CONTENT_SIGNAL,
            action=SignalAction.ANNOTATE,
            note=attach_decoded("\n  ".join([header, *opaque]), decoded),
            flags=[OPAQUE_CONTENT_SIGNAL] if flagged else [],
        )


__all__ = ["OPAQUE_CONTENT_SIGNAL", "OpaqueContentSignal", "shannon_entropy"]
