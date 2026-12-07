"""Text of a tool result, whether it is a string or a list of content blocks.

MCP tools return a list of blocks (``[{"type": "text", "text": ...}, ...]``),
built-in tools a string. Checks, signals and logs read the text through
``content_text``; cleanup and tagging rewrite the text blocks through
``map_text_blocks`` / ``frame_text_blocks`` and keep the list a list.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.messages import BaseMessage

ToolContent = str | list[Any]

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


__all__ = [
    "GUARD_REDACTED_KEY",
    "ToolContent",
    "content_text",
    "frame_text_blocks",
    "map_text_blocks",
    "message_text",
    "text_blocks",
]
