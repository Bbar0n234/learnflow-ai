"""Text of a tool result, whether it is a string or a list of content blocks.

MCP tools return a list of blocks (``[{"type": "text", "text": ...}, ...]``),
built-in tools a string. Checks, signals and logs read the text through
``content_text``; cleanup and tagging rewrite the text blocks through
``map_text_blocks`` / ``frame_text_blocks`` and keep the list a list;
``replace_text_span`` takes a part of that text out by its offsets, and
``without_unchecked_part`` does so for the part of a result its check did
not read.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog
from langchain_core.messages import BaseMessage, ToolMessage

logger = structlog.get_logger()

ToolContent = str | list[Any]

# Slot of the note that stands for a cut part: the number of characters cut.
_CHARS_SLOT = "{chars}"

# Mark in ``additional_kwargs`` of the stub that replaced a tool result the
# ``tool_result`` check refused. The stub is the system's text, not the
# tool's: the sources of the call signals skip it.
GUARD_REDACTED_KEY = "guard_redacted"


def _is_text_block(block: Any) -> bool:
    return isinstance(block, str) or (
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )


def _block_text(block: Any) -> str:
    return block if isinstance(block, str) else str(block["text"])


def _with_text(block: Any, text: str) -> Any:
    return text if isinstance(block, str) else {**block, "text": text}


def content_text(content: ToolContent) -> str:
    """The text of the content: the string itself or its text blocks joined.

    Non-text blocks (images, files) carry no text and are skipped.
    """
    if isinstance(content, str):
        return content
    return "\n".join(_block_text(block) for block in content if _is_text_block(block))


def text_blocks(content: ToolContent) -> list[str]:
    """The text blocks of the content, each apart; a string is one block."""
    if isinstance(content, str):
        return [content]
    return [_block_text(block) for block in content if _is_text_block(block)]


def message_text(message: BaseMessage) -> str:
    return content_text(message.content)


def map_text_blocks(
    content: ToolContent, transform: Callable[[str], str]
) -> ToolContent:
    """Apply ``transform`` to every text block; a string is one text block.

    Returns a new value of the same shape; the input is not mutated.
    """
    if isinstance(content, str):
        return transform(content)
    return [
        _with_text(block, transform(_block_text(block)))
        if _is_text_block(block)
        else block
        for block in content
    ]


def frame_text_blocks(content: ToolContent, prefix: str, suffix: str) -> ToolContent:
    """Put ``prefix`` before the first text block and ``suffix`` after the last.

    A list without text blocks gets one text block of its own in front, so a
    frame is never silently dropped.
    """
    if isinstance(content, str):
        return f"{prefix}{content}{suffix}"
    text_indices = [i for i, block in enumerate(content) if _is_text_block(block)]
    if not text_indices:
        return [{"type": "text", "text": f"{prefix}{suffix}"}, *content]
    first, last = text_indices[0], text_indices[-1]
    framed = list(content)
    framed[first] = _with_text(framed[first], prefix + _block_text(framed[first]))
    framed[last] = _with_text(framed[last], _block_text(framed[last]) + suffix)
    return framed


def replace_text_span(
    content: ToolContent, start: int, end: int, replacement: str
) -> ToolContent:
    """Put ``replacement`` in place of characters ``start:end`` of the text.

    The offsets count over ``content_text(content)`` — the text blocks
    joined by a line break — so a span found in the checked text is cut out
    of the very blocks it came from. The replacement goes where the span
    starts; a text block the span covers whole is dropped, non-text blocks
    stay. Returns a new value of the same shape.
    """
    if isinstance(content, str):
        return f"{content[:start]}{replacement}{content[end:]}"
    kept: list[Any] = []
    offset = 0
    replaced = False
    for block in content:
        if not _is_text_block(block):
            kept.append(block)
            continue
        text = _block_text(block)
        cut_from = max(start - offset, 0)
        cut_to = min(end - offset, len(text))
        # The next block starts past this one and the line break joining them.
        offset += len(text) + 1
        if cut_from >= cut_to:
            kept.append(block)
            continue
        rest = text[:cut_from] + ("" if replaced else replacement) + text[cut_to:]
        replaced = True
        if rest:
            kept.append(_with_text(block, rest))
    return kept


def without_unchecked_part(
    message: ToolMessage, span: tuple[int, int] | None, note: str
) -> ToolMessage:
    """A tool result without the part its check did not read.

    ``span`` holds offsets in the checked text — ``message_text(message)``;
    ``None`` means all of it was read and the message comes back as it is.
    ``note`` stands in place of the cut part, its ``{chars}`` slot filled
    with the number of characters cut: the agent reads only what was
    checked, and knows the result is not whole. The author of a page picks
    its length, so the part past what a check covers is never shown.
    """
    if span is None:
        return message
    start, end = span
    logger.warning(
        "tool_result unchecked part cut", tool=message.name, cut_chars=end - start
    )
    filled = note.replace(_CHARS_SLOT, str(end - start))
    return message.model_copy(
        update={"content": replace_text_span(message.content, start, end, filled)}
    )


__all__ = [
    "GUARD_REDACTED_KEY",
    "ToolContent",
    "content_text",
    "frame_text_blocks",
    "map_text_blocks",
    "message_text",
    "replace_text_span",
    "text_blocks",
    "without_unchecked_part",
]
