"""Deterministic detectors.

Pure functions with no collaborators — solitary unit, tables via parametrize.
Each detector's ``inspect`` returns a ``SignalOutcome`` or ``None``.
"""

from __future__ import annotations

import pytest
from app.agent.security.detectors.base import SignalAction
from app.agent.security.detectors.unicode import (
    UnicodeDetector,
    detect_invisible_chars,
    invisible_codepoints,
    sanitize_invisible_chars,
)
from app.agent.security.types import SignalContext

# --- unicode detector -----------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        "hello​world",  # zero-width space (Cf)
        "soft­hyphen",  # soft hyphen (Cf)
        "rtl‮override",  # right-to-left override (Cf)
        "puachar",  # private use area (Co)
    ],
)
def test_detect_invisible_chars_flags_suspicious_codepoints(text: str) -> None:
    assert detect_invisible_chars(text) is True


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    ["plain ascii text", "accented café déjà", "emoji 🚀 ok", ""],
)
def test_detect_invisible_chars_passes_legit_text(text: str) -> None:
    assert detect_invisible_chars(text) is False


@pytest.mark.unit
def test_unicode_detector_hits_on_invisible_char() -> None:
    detector = UnicodeDetector()

    hit = detector.inspect("normal​text", SignalContext())

    assert hit is not None
    assert hit.action is SignalAction.DENY
    assert hit.signal == "invisible_chars"


@pytest.mark.unit
def test_unicode_detector_misses_on_clean_text() -> None:
    detector = UnicodeDetector()

    assert detector.inspect("perfectly normal", SignalContext()) is None


# --- unicode: which codepoints fired, and getting rid of them -------------
#
# A hit's ``detail`` reaches the SIEM event verbatim, and the one thing an
# operator needs from it is *which* codepoint fired — a BOM off an extracted
# PDF reads differently from an RTL override placed by hand. The same two
# helpers also feed the sanitizing policy in ``app.agent.tool_guards``, so the
# reporting and the removal are pinned here, at the source, once.

# Soft hyphen twice, BOM once, in that order — one buffer that separates
# "distinct" from "every occurrence" and pins the ordering at the same time.
_REPEATING_INVISIBLES = "a­b﻿c­d"


@pytest.mark.unit
def test_invisible_codepoints_reports_each_codepoint_once_in_order_of_appearance() -> (
    None
):
    # Distinct, not one entry per occurrence: a soft hyphen repeated across an
    # extracted page is one fact about the buffer, and an event that grew with
    # the input would be metadata nobody can read.
    assert invisible_codepoints(_REPEATING_INVISIBLES) == ["U+00AD", "U+FEFF"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    ["plain ascii text", "accented café déjà", "emoji 🚀 ok", ""],
)
def test_invisible_codepoints_empty_for_legit_text(text: str) -> None:
    assert invisible_codepoints(text) == []


@pytest.mark.unit
def test_unicode_detector_details_name_the_codepoints_that_fired() -> None:
    detector = UnicodeDetector()

    hit = detector.inspect(_REPEATING_INVISIBLES, SignalContext())

    assert hit is not None
    assert hit.detail["codepoints"] == ["U+00AD", "U+FEFF"]
    assert hit.detail["distinct_codepoints"] == 2


@pytest.mark.unit
def test_unicode_detector_details_cap_the_list_but_still_count_the_rest() -> None:
    # A pathological buffer must not turn one event into a megabyte of
    # metadata — the list is truncated at 20, but the count stays honest, so
    # the truncation is visible instead of silently under-reporting.
    detector = UnicodeDetector()
    twenty_five_pua_chars = "".join(chr(0xE000 + i) for i in range(25))

    hit = detector.inspect(twenty_five_pua_chars, SignalContext())

    assert hit is not None
    assert len(hit.detail["codepoints"]) == 20
    assert hit.detail["codepoints"][0] == "U+E000"
    assert hit.detail["codepoints"][-1] == "U+E013"  # the 20th, in order
    assert hit.detail["distinct_codepoints"] == 25


@pytest.mark.unit
def test_sanitize_invisible_chars_drops_the_invisible_and_keeps_everything_else() -> (
    None
):
    # Removal, not replacement: what is left is what a human already saw on
    # screen — line breaks, accents and emoji included — minus the channel a
    # hidden instruction would have travelled through.
    poisoned = "stdout:\na­b﻿c — café 🚀"

    assert sanitize_invisible_chars(poisoned) == "stdout:\nabc — café 🚀"


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    ["plain ascii text", "accented café déjà", "emoji 🚀 ok", ""],
)
def test_sanitize_invisible_chars_leaves_clean_text_alone(text: str) -> None:
    assert sanitize_invisible_chars(text) == text
