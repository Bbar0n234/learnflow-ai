"""Unit: ``ToolMessage`` -> wire shape, the road a finished tool call takes.

``tool_result_envelope``/``artifact_envelopes`` are pure functions of a single
``ToolMessage`` — the ``custom``-channel envelopes the tools node writes
itself, per finished call, including the artifact ``type``->``artifact_type``
remap. ``artifact_envelopes`` reads ``ToolMessage.artifact`` as a *list* (one
element per file the call touched) and turns each element into its own
``artifact_created``/``artifact_updated`` envelope, keyed by that element's
``kind``.

Why the node writes the result itself: a node update reaches the runner only
when the *whole* batch is done, so a result emitted from the update would make
every call of a turn wait for the slowest one.
"""

from __future__ import annotations

import pytest
from app.agent.stream_events import (
    artifact_envelopes,
    make_tool_result_reporter,
    tool_result_envelope,
)
from app.agent.text_limits import TRUNCATION_LIMIT
from langchain_core.messages import ToolMessage


@pytest.mark.unit
def test_a_tool_message_becomes_a_tool_result_envelope() -> None:
    message = ToolMessage(content="result", tool_call_id="c1", name="search")

    assert tool_result_envelope(message) == {
        "type": "tool_result",
        "data": {
            "call_id": "c1",
            "tool": "search",
            "status": "success",
            "content": "result",
            "truncated": False,
        },
    }


@pytest.mark.unit
def test_a_nested_call_is_attributed_to_its_parent() -> None:
    # The subagent's own tool calls ride the same envelope; the only difference
    # is the attribution the feed nests them by.
    message = ToolMessage(content="result", tool_call_id="c1", name="search")

    envelope = tool_result_envelope(message, parent_call_id="outer-1")

    assert envelope["data"]["parent_call_id"] == "outer-1"


@pytest.mark.unit
def test_create_artifact_yields_an_artifact_envelope_with_remapped_type() -> None:
    message = ToolMessage(
        content="ok",
        tool_call_id="c1",
        name="create_artifact",
        artifact=[{"type": "note", "id": "a1", "title": "T", "kind": "created"}],
    )

    envelopes = artifact_envelopes(message)

    assert len(envelopes) == 1
    envelope = envelopes[0]
    assert envelope["type"] == "artifact_created"
    assert envelope["data"]["artifact_type"] == "note"
    assert "type" not in envelope["data"]
    assert "kind" not in envelope["data"]
    assert envelope["data"]["id"] == "a1"


@pytest.mark.unit
def test_create_artifact_without_artifact_payload_yields_no_artifact_envelope() -> None:
    message = ToolMessage(content="ok", tool_call_id="c1", name="create_artifact")

    assert artifact_envelopes(message) == []


@pytest.mark.unit
def test_an_updated_element_yields_an_artifact_updated_envelope_with_its_diff() -> None:
    # A job/write_file overwrite reports kind="updated" with a line-count diff
    # (design-brief § «Артефакты»); the event type carries the distinction, so
    # kind itself is dropped from the payload rather than forwarded raw.
    message = ToolMessage(
        content="ok",
        tool_call_id="c1",
        name="write_file",
        artifact=[
            {
                "type": "md",
                "id": "a1",
                "title": "notes.md",
                "kind": "updated",
                "diff": {"added": 3, "removed": 1},
            }
        ],
    )

    envelopes = artifact_envelopes(message)

    assert len(envelopes) == 1
    assert envelopes[0]["type"] == "artifact_updated"
    assert envelopes[0]["data"] == {
        "id": "a1",
        "title": "notes.md",
        "artifact_type": "md",
        "diff": {"added": 3, "removed": 1},
    }


@pytest.mark.unit
def test_a_binary_update_still_carries_an_explicit_null_diff() -> None:
    # `_artifact_item` omits `diff` entirely when the file is binary or over the
    # copy budget, but the wire contract (design-brief § «Создание vs
    # обновление»: «для бинарных — тоже `null`») and the frontend type declare
    # the field as always present on `artifact_updated`. A missing key is not a
    # null: the envelope has to spell it out.
    message = ToolMessage(
        content="ok",
        tool_call_id="c1",
        name="run_command",
        artifact=[
            {
                "type": "png",
                "path": "chart.png",
                "title": "chart.png",
                "kind": "updated",
            }
        ],
    )

    envelopes = artifact_envelopes(message)

    assert envelopes[0]["type"] == "artifact_updated"
    assert "diff" in envelopes[0]["data"]
    assert envelopes[0]["data"]["diff"] is None


@pytest.mark.unit
def test_a_legacy_dict_artifact_yields_no_envelope() -> None:
    # Pre-iteration tools keyed `artifact` as a single dict; iterating it walks
    # its string keys and `dict(item)` on a `str` raises. The guard is kept in
    # sync with the read side (`checkpoint_history._artifact_parts`) rather than
    # trusted to be unreachable on a live run.
    message = ToolMessage(
        content="ok",
        tool_call_id="c1",
        name="create_artifact",
        artifact={"id": "a1", "title": "T", "type": "note"},
    )

    assert artifact_envelopes(message) == []


@pytest.mark.unit
def test_multiple_elements_yield_one_envelope_each_in_order() -> None:
    # A job touching several files -> N envelopes off one ToolMessage
    # (design-brief: "джоба с N файлами -> N ArtifactPart").
    message = ToolMessage(
        content="ok",
        tool_call_id="c1",
        name="execute_code",
        artifact=[
            {"type": "png", "id": "a1", "title": "plot.png", "kind": "created"},
            {
                "type": "csv",
                "id": "a2",
                "title": "data.csv",
                "kind": "updated",
                "diff": {"added": 2, "removed": 0},
            },
        ],
    )

    envelopes = artifact_envelopes(message)

    assert [e["type"] for e in envelopes] == ["artifact_created", "artifact_updated"]
    assert [e["data"]["id"] for e in envelopes] == ["a1", "a2"]


# --- tool_result: status and truncation --------------------------------------


@pytest.mark.unit
def test_failed_tool_execution_is_reported_as_status_error() -> None:
    # The feed has to tell a failed action from a successful one; the status
    # comes straight from the ``ToolMessage`` (set either by the tool itself or
    # by ``ToolNode``'s error handling).
    message = ToolMessage(
        content="boom: connection refused",
        tool_call_id="c1",
        name="search",
        status="error",
    )

    data = tool_result_envelope(message)["data"]

    assert data["status"] == "error"
    assert data["content"] == "boom: connection refused"


@pytest.mark.unit
def test_oversized_tool_result_is_truncated_and_flagged() -> None:
    message = ToolMessage(
        content="y" * (TRUNCATION_LIMIT * 3),
        tool_call_id="c1",
        name="read_url",
    )

    data = tool_result_envelope(message)["data"]

    assert len(data["content"]) == TRUNCATION_LIMIT
    assert data["truncated"] is True


# --- artifact_created: by attribute, not by tool name ------------------------


@pytest.mark.unit
def test_any_tool_returning_an_artifact_gets_an_artifact_envelope() -> None:
    # The event follows ``response_format="content_and_artifact"``, so a tool
    # outside the former hardcoded whitelist gets it too — that is the whole
    # point of the by-attribute rule (streaming.md § «tool_result /
    # artifact_created»).
    message = ToolMessage(
        content="ok",
        tool_call_id="c1",
        name="some_future_tool",
        artifact=[{"type": "image", "id": "a9", "title": "Diagram", "kind": "created"}],
    )

    envelopes = artifact_envelopes(message)

    assert len(envelopes) == 1
    assert envelopes[0]["type"] == "artifact_created"
    assert envelopes[0]["data"] == {
        "artifact_type": "image",
        "id": "a9",
        "title": "Diagram",
    }


@pytest.mark.unit
def test_a_reporter_puts_the_result_before_its_artifact() -> None:
    # Order is contract: the feed attaches the artifact to the row the result
    # just closed, so one writer emits both, result first.
    written: list[dict[str, object]] = []
    message = ToolMessage(
        content="ok",
        tool_call_id="c1",
        name="create_artifact",
        artifact=[{"type": "note", "id": "a1", "title": "T", "kind": "created"}],
    )

    make_tool_result_reporter(written.append)(message)

    assert [item["type"] for item in written] == ["tool_result", "artifact_created"]


@pytest.mark.unit
def test_a_reporter_emits_one_envelope_per_artifact_element() -> None:
    # A job that touched two files reports its result once, then two artifact
    # envelopes — the reporter, not the caller, fans the list out.
    written: list[dict[str, object]] = []
    message = ToolMessage(
        content="ok",
        tool_call_id="c1",
        name="execute_code",
        artifact=[
            {"type": "png", "id": "a1", "title": "plot.png", "kind": "created"},
            {"type": "csv", "id": "a2", "title": "data.csv", "kind": "created"},
        ],
    )

    make_tool_result_reporter(written.append)(message)

    assert [item["type"] for item in written] == [
        "tool_result",
        "artifact_created",
        "artifact_created",
    ]
