from __future__ import annotations

import unicodedata

from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import CallView
from app.agent.security.types import Checkpoint, SignalContext

INVISIBLE_CHARS_SIGNAL = "invisible_chars"

# Unicode General Categories used in prompt injection attacks:
#   Cf (Format)      — zero-width space, soft hyphen, RTL/LTR override, BOM
#   Co (Private Use) — PUA characters (U+E000–U+F8FF)
#   Cn (Unassigned)  — unused codepoints, no legitimate text use
_SUSPICIOUS_CATEGORIES = frozenset(("Cf", "Co", "Cn"))

# How many distinct codepoints a hit reports. The list travels into a SIEM
# event's metadata, and what identifies a hit is *which* codepoints appeared,
# not how many different ones a large buffer managed to accumulate — a
# pathological input must not turn one event into a megabyte of metadata.
_MAX_REPORTED_CODEPOINTS = 20


def _is_invisible(char: str) -> bool:
    if ord(char) <= 127:
        return False
    return unicodedata.category(char) in _SUSPICIOUS_CATEGORIES


def detect_invisible_chars(text: str) -> bool:
    return any(_is_invisible(char) for char in text)


def invisible_codepoints(text: str) -> list[str]:
    """Distinct suspicious codepoints as ``U+XXXX``, in order of first appearance.

    Distinct, not one entry per occurrence: a soft hyphen repeated four
    hundred times across an extracted PDF page is one fact about the buffer,
    reported once.
    """
    found: dict[str, None] = {}
    for char in text:
        if _is_invisible(char):
            found.setdefault(f"U+{ord(char):04X}", None)
    return list(found)


def sanitize_invisible_chars(text: str) -> str:
    """Drop every suspicious codepoint from ``text``.

    Removal, not replacement: the characters carry no visible glyph, so
    deleting them leaves the text a human (and the model) reads exactly as
    before, minus the channel an invisible instruction would travel through.
    The tools node applies it to every tool result
    (``app.agent.tool_guards``, free rule ``invisible_chars_cleanup``).
    """
    if not detect_invisible_chars(text):
        return text
    return "".join(char for char in text if not _is_invisible(char))


# Invisible characters that change what a reader sees or smuggle text past
# them: bidi overrides and isolates, and tag characters. Other format
# characters — ZWJ in emoji, a soft hyphen, a BOM from a word processor —
# are ordinary in text a teacher pastes and are no signal on a call.
_DANGEROUS_RANGES = (
    (0x202A, 0x202E),
    (0x2066, 0x2069),
    (0xE0000, 0xE007F),
)


def _is_dangerous(char: str) -> bool:
    code = ord(char)
    return any(low <= code <= high for low, high in _DANGEROUS_RANGES)


def dangerous_codepoints(text: str) -> list[str]:
    """Distinct bidi-control and tag codepoints as ``U+XXXX``, in order."""
    found: dict[str, None] = {}
    for char in text:
        if _is_dangerous(char):
            found.setdefault(f"U+{ord(char):04X}", None)
    return list(found)


__all__ = [
    "INVISIBLE_CHARS_SIGNAL",
    "DangerousCharsSignal",
    "UnicodeDetector",
    "dangerous_codepoints",
    "detect_invisible_chars",
    "invisible_codepoints",
    "sanitize_invisible_chars",
]


class DangerousCharsSignal:
    """Refuse an outgoing call whose arguments carry bidi-control or tag characters."""

    name = INVISIBLE_CHARS_SIGNAL

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        codepoints: dict[str, None] = {}
        for text in view.all_texts():
            for codepoint in dangerous_codepoints(text):
                codepoints.setdefault(codepoint, None)
        if not codepoints:
            return None
        found = list(codepoints)
        return SignalOutcome(
            signal=INVISIBLE_CHARS_SIGNAL,
            action=SignalAction.DENY,
            detail={
                "codepoints": found[:_MAX_REPORTED_CODEPOINTS],
                "distinct_codepoints": len(found),
            },
        )


_METADATA_ONLY = frozenset({Checkpoint.MCP_METADATA})


class UnicodeDetector:
    """Every suspicious invisible character, in tool descriptions.

    Tool results are not inspected: their invisible characters are removed
    before the check (``app.agent.tool_guards``).
    """

    name = "unicode"

    def __init__(self, checkpoints: frozenset[Checkpoint] = _METADATA_ONLY) -> None:
        self.applies_to = checkpoints

    def inspect(self, content: str, ctx: SignalContext) -> SignalOutcome | None:
        """Report which codepoints fired, not just that something did.

        ``detail`` reaches the SIEM event verbatim, and an operator triaging a
        hit needs the codepoint to tell a BOM in extracted text apart from an
        RTL override placed by hand.
        """
        codepoints = invisible_codepoints(content)
        if not codepoints:
            return None
        return SignalOutcome(
            signal=INVISIBLE_CHARS_SIGNAL,
            action=SignalAction.DENY,
            detail={
                "codepoints": codepoints[:_MAX_REPORTED_CODEPOINTS],
                "distinct_codepoints": len(codepoints),
            },
        )
