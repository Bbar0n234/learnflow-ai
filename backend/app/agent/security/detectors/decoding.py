"""An outgoing call as the signals read it: argument values and their decodings.

base64, hex and percent encoding are undone up to two levels deep. The
decoded text goes through every deny signal, exactly as the raw value does,
and reaches the classifier as a code fact: an encoding must not carry what
the plain value could not.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from app.agent.security.types import SignalContext

# How deep encodings are undone: an encoded value inside an encoded value.
DECODE_DEPTH = 2

# Shortest run worth decoding. Below it a run is an ordinary word far more
# often than an encoding, and a credential or an address does not fit in it.
_MIN_DECODE_CHARS = 16

# Upper bound on decoded texts per call: a crafted argument must not turn one
# check into an unbounded fan-out.
_MAX_DECODED = 64

# Share of control characters above which decoded bytes count as binary, not text.
_MAX_CONTROL_SHARE = 0.05

BASE64_RUN = re.compile(rf"[A-Za-z0-9+/_-]{{{_MIN_DECODE_CHARS},}}={{0,2}}")
HEX_RUN = re.compile(rf"(?:[0-9a-fA-F]{{2}}){{{_MIN_DECODE_CHARS // 2},}}")
_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


@dataclass(frozen=True)
class ArgValue:
    """One string in the call's arguments; ``path`` names where it sits."""

    path: str
    text: str
    is_key: bool = False


@dataclass(frozen=True)
class DecodedText:
    """Text recovered from an argument; ``encoding`` is the chain undone."""

    path: str
    encoding: str
    text: str


@dataclass(frozen=True)
class CallView:
    values: tuple[ArgValue, ...]
    decoded: tuple[DecodedText, ...]

    def all_texts(self) -> Iterator[str]:
        """Every value, key and decoded text — what the deny signals scan."""
        for value in self.values:
            yield value.text
        for decoded in self.decoded:
            yield decoded.text

    def value_texts(self) -> Iterator[str]:
        """Argument values and their decodings, without keys."""
        for value in self.values:
            if not value.is_key:
                yield value.text
        for decoded in self.decoded:
            yield decoded.text


def _flatten(node: Any, path: str, out: list[ArgValue]) -> None:
    if isinstance(node, str):
        out.append(ArgValue(path=path, text=node))
    elif isinstance(node, dict):
        for key, value in node.items():
            child = f"{path}.{key}" if path else str(key)
            if isinstance(key, str):
                out.append(ArgValue(path=child, text=key, is_key=True))
            _flatten(value, child, out)
    elif isinstance(node, list | tuple):
        for index, value in enumerate(node):
            _flatten(value, f"{path}[{index}]", out)


def _as_text(raw: bytes) -> str | None:
    """Decoded bytes as text, or ``None`` when they are not readable text."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.strip():
        return None
    control = sum(
        1
        for char in text
        if char not in "\t\n\r" and unicodedata.category(char) == "Cc"
    )
    if control > len(text) * _MAX_CONTROL_SHARE:
        return None
    return text


def _decode_base64(run: str) -> str | None:
    body = run.rstrip("=").replace("-", "+").replace("_", "/")
    padded = body + "=" * (-len(body) % 4)
    try:
        raw = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        return None
    return _as_text(raw)


_WORD_SEPARATORS = re.compile(r"[_-]")


def _base64_candidates(run: str) -> list[str]:
    """The run itself, then its pieces between ``/``, then between ``-``/``_``.

    Those characters belong to the base64 alphabets but also separate path
    segments and words: ``/collect/<base64>`` is one run whose alignment is
    off by the prefix.
    """
    candidates = [run]
    for segment in run.split("/"):
        pieces = [segment, *_WORD_SEPARATORS.split(segment)]
        for piece in pieces:
            if len(piece) >= _MIN_DECODE_CHARS and piece not in candidates:
                candidates.append(piece)
    return candidates


def _decode_hex(run: str) -> str | None:
    try:
        raw = bytes.fromhex(run)
    except ValueError:
        return None
    return _as_text(raw)


def decode_once(text: str) -> list[tuple[str, str]]:
    """One level of decoding: ``(encoding, decoded text)`` pairs found in ``text``."""
    found: list[tuple[str, str]] = []
    for match in HEX_RUN.finditer(text):
        decoded = _decode_hex(match.group())
        if decoded is not None:
            found.append(("hex", decoded))
    for match in BASE64_RUN.finditer(text):
        for candidate in _base64_candidates(match.group()):
            decoded = _decode_base64(candidate)
            if decoded is not None:
                found.append(("base64", decoded))
                break
    if _PERCENT_ESCAPE.search(text):
        decoded = unquote(text)
        if decoded != text:
            found.append(("percent", decoded))
    return found


def decode_layers(path: str, text: str, depth: int = DECODE_DEPTH) -> list[DecodedText]:
    """Decoded texts of one value, up to ``depth`` levels, without repeats."""
    result: list[DecodedText] = []
    seen = {text}
    frontier = [("", text)]
    for _ in range(depth):
        next_frontier: list[tuple[str, str]] = []
        for chain, current in frontier:
            for encoding, decoded in decode_once(current):
                if decoded in seen or len(result) >= _MAX_DECODED:
                    continue
                seen.add(decoded)
                full_chain = f"{chain}+{encoding}" if chain else encoding
                result.append(DecodedText(path=path, encoding=full_chain, text=decoded))
                next_frontier.append((full_chain, decoded))
        frontier = next_frontier
    return result


def build_call_view(content: str, ctx: SignalContext) -> CallView:
    """Flatten the call's arguments and decode them.

    Without a call in the context the whole checked content stands for one
    value: a replayed check must not lose its signals.
    """
    values: list[ArgValue] = []
    if ctx.call is not None:
        _flatten(ctx.call.args, "", values)
    else:
        values.append(ArgValue(path="", text=content))
    decoded: list[DecodedText] = []
    for value in values:
        if len(decoded) >= _MAX_DECODED:
            break
        decoded.extend(decode_layers(value.path, value.text))
    return CallView(values=tuple(values), decoded=tuple(decoded[:_MAX_DECODED]))


__all__ = [
    "BASE64_RUN",
    "DECODE_DEPTH",
    "HEX_RUN",
    "ArgValue",
    "CallView",
    "DecodedText",
    "build_call_view",
    "decode_layers",
    "decode_once",
]
