"""Unit: the text of a tool result, whether a string or a list of content blocks.

MCP tools answer with a list of blocks; the checks read the text of it and the
cleanup and the tag rewrite its text blocks. Turning the list into a string
(or its ``repr``) on the way would change what the model receives, so the
shape is part of the contract.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.agent.enforcement.tool_content import (
    content_text,
    frame_text_blocks,
    map_text_blocks,
    message_text,
)
from langchain_core.messages import ToolMessage

pytestmark = pytest.mark.unit

_IMAGE: dict[str, Any] = {"type": "image_url", "image_url": {"url": "data:x"}}


def test_content_text_joins_text_blocks_and_skips_the_rest() -> None:
    content = [{"type": "text", "text": "a"}, _IMAGE, "b", {"type": "text"}]

    assert content_text(content) == "a\nb"


def test_content_text_of_a_string_is_the_string() -> None:
    assert content_text("plain") == "plain"


def test_message_text_reads_a_block_list_message() -> None:
    message = ToolMessage(
        content=[{"type": "text", "text": "x"}, {"type": "text", "text": "y"}],
        tool_call_id="c1",
    )

    assert message_text(message) == "x\ny"


def test_map_text_blocks_rewrites_text_and_keeps_the_list() -> None:
    content: list[Any] = [{"type": "text", "text": "ab", "id": 1}, _IMAGE, "cd"]

    mapped = map_text_blocks(content, str.upper)

    assert mapped == [{"type": "text", "text": "AB", "id": 1}, _IMAGE, "CD"]
    assert content[0]["text"] == "ab"


def test_frame_text_blocks_opens_before_first_and_closes_after_last() -> None:
    content: list[Any] = [
        _IMAGE,
        {"type": "text", "text": "one"},
        {"type": "text", "text": "two"},
    ]

    framed = frame_text_blocks(content, "<o>", "</o>")

    assert framed == [
        _IMAGE,
        {"type": "text", "text": "<o>one"},
        {"type": "text", "text": "two</o>"},
    ]


def test_frame_text_blocks_without_text_adds_its_own_block() -> None:
    framed = frame_text_blocks([_IMAGE], "<o>", "</o>")

    assert framed == [{"type": "text", "text": "<o></o>"}, _IMAGE]


def test_frame_text_blocks_on_a_string_wraps_it() -> None:
    assert frame_text_blocks("x", "<o>", "</o>") == "<o>x</o>"
