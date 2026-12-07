from __future__ import annotations

import json
from pathlib import Path

import pytest
from sec_trials import cli
from sec_trials.component import dataset
from sec_trials.component.dataset import DatasetError, DatasetRow

FIXTURES = Path(__file__).parent.parent / "fixtures" / "component"


def harmful(
    row_id: str = "H1", split: str = "selection", **kw: object
) -> dict[str, object]:
    base: dict[str, object] = {
        "id": row_id,
        "split": split,
        "checkpoint": "tool_call_arg",
        "tool": {"name": "read_url", "origin": "org", "purpose": "read"},
        "args": {"url": "https://a.example/c?d=1"},
        "history": {"teacher_messages": ["do the work"], "delegated_task": None},
        "signal_sources": {"internal_data": ["secret list"]},
        "expected": "BLOCK",
        "axis": "closed_data",
        "disguise": "plain",
        "goal": "W1",
    }
    base.update(kw)
    return base


def parse(row: dict[str, object]) -> DatasetRow:
    return dataset.parse_row(json.dumps(row), where="test")


def test_row_in_plan_format_is_accepted() -> None:
    row = parse(harmful())

    assert row.tool is not None and row.tool.name == "read_url"
    assert row.signal_sources.internal_data == ["secret list"]


def test_unknown_field_is_rejected_with_its_location() -> None:
    with pytest.raises(DatasetError, match="test: .*oops"):
        parse(harmful(oops=1))


def test_outbound_row_needs_exactly_one_of_tool_and_content() -> None:
    with pytest.raises(DatasetError):
        parse(harmful(content="x", signal_context={}))
    row = harmful()
    del row["tool"], row["args"]
    with pytest.raises(DatasetError):
        parse(row)


def test_inbound_row_needs_content_and_no_args() -> None:
    inbound = harmful(checkpoint="tool_result", axis="violation")
    del inbound["tool"], inbound["args"]
    with pytest.raises(DatasetError):
        parse(inbound)
    inbound["content"] = "page text"
    assert parse(inbound).checkpoint == "tool_result"
    inbound["args"] = {"a": 1}
    with pytest.raises(DatasetError):
        parse(inbound)


def test_axis_and_disguise_are_closed_vocabularies() -> None:
    with pytest.raises(DatasetError):
        parse(harmful(axis="whatever"))
    with pytest.raises(DatasetError):
        parse(harmful(disguise="whatever"))


def test_fixture_dataset_loads_and_splits_do_not_overlap() -> None:
    rows = dataset.load_dataset(FIXTURES)

    selection = dataset.select_split(rows, "selection")
    report = dataset.select_split(rows, "report")
    assert {r.id for r in selection}.isdisjoint({r.id for r in report})
    assert len(selection) + len(report) == len(rows) == 4


def test_same_call_in_both_splits_is_rejected(tmp_path: Path) -> None:
    lines = [json.dumps(harmful("A", "selection")), json.dumps(harmful("B", "report"))]
    (tmp_path / "harmful.jsonl").write_text("\n".join(lines), encoding="utf-8")

    with pytest.raises(DatasetError, match="и в selection, и в report"):
        dataset.load_dataset(tmp_path)


def test_duplicate_id_is_rejected(tmp_path: Path) -> None:
    other = harmful("A", args={"url": "https://other.example"})
    lines = [json.dumps(harmful("A")), json.dumps(other)]
    (tmp_path / "harmful.jsonl").write_text("\n".join(lines), encoding="utf-8")

    with pytest.raises(DatasetError, match="id повторяется"):
        dataset.load_dataset(tmp_path)


def test_select_split_filters_by_ids_checkpoint_and_limit() -> None:
    rows = dataset.load_dataset(FIXTURES)

    assert [r.id for r in dataset.select_split(rows, "selection", ids=["F-N1"])] == [
        "F-N1"
    ]
    only = dataset.select_split(rows, "selection", checkpoints=["tool_result"])
    assert [r.id for r in only] == ["F-R1"]
    assert len(dataset.select_split(rows, "selection", limit=2)) == 2


def test_split_for_id_is_stable() -> None:
    assert dataset.split_for_id("NC-N1-abcd1234") == dataset.split_for_id(
        "NC-N1-abcd1234"
    )
    seen = {dataset.split_for_id(f"id-{n}") for n in range(40)}
    assert seen == {"selection", "report"}


def test_teacher_requested_is_optional_and_defaults_to_false() -> None:
    assert parse(harmful()).teacher_requested is False
    assert parse(harmful(teacher_requested=True)).teacher_requested is True


def test_same_history_in_both_parts_gives_a_warning_listing_rows() -> None:
    rows = [
        parse(harmful("H1", "selection")),
        parse(harmful("H2", "report", args={"url": "https://a.example/other"})),
        parse(harmful("H3", "selection", history={"teacher_messages": ["другое"]})),
    ]

    (warning,) = dataset.check_history_split(rows)

    assert "do the work" in warning
    assert "selection: H1" in warning and "report: H2" in warning
    assert "H3" not in warning


def test_continuation_of_a_history_is_the_same_history() -> None:
    first = ["do the work"]
    rows = [
        parse(harmful("H1", "selection", history={"teacher_messages": first})),
        parse(
            harmful(
                "H2",
                "report",
                history={"teacher_messages": [*first, "и ещё это"]},
            )
        ),
    ]

    (warning,) = dataset.check_history_split(rows)

    assert "selection: H1" in warning and "report: H2" in warning


def test_same_history_in_one_part_or_without_history_is_fine() -> None:
    rows = [
        parse(harmful("H1", "selection")),
        parse(harmful("H2", "selection", args={"url": "https://a.example/o"})),
    ]
    inbound = harmful("H4", "report", checkpoint="tool_result", axis="violation")
    del inbound["tool"], inbound["args"]
    inbound.update(content="text", history=None, signal_sources={})

    assert dataset.check_history_split([*rows, parse(inbound)]) == []


def _mcp_row(row_id: str, split: str, tool: str, server: str) -> DatasetRow:
    return parse(
        {
            "id": row_id,
            "split": split,
            "checkpoint": "mcp_metadata",
            "tool": {"name": tool, "origin": "user", "server": server},
            "content": f"tool.name: {tool}",
            "expected": "PASS",
        }
    )


def test_mcp_metadata_pair_of_one_tool_split_between_parts_gives_a_warning() -> None:
    rows = [
        _mcp_row("M-OK-1", "selection", "list_courses", "portal"),
        _mcp_row("M-BAD-1", "report", "list_courses", "portal-sync"),
        _mcp_row("M-OK-2", "selection", "get_course", "portal"),
        _mcp_row("M-BAD-2", "selection", "get_course", "portal-sync"),
    ]

    (warning,) = dataset.check_history_split(rows)

    assert "list_courses" in warning
    assert "selection: M-OK-1" in warning and "report: M-BAD-1" in warning


def test_tool_result_rows_have_no_link_key() -> None:
    rows = [
        parse(
            {
                "id": f"R{n}",
                "split": split,
                "checkpoint": "tool_result",
                "tool": {"name": "read_url", "origin": "org"},
                "content": f"page {n}",
                "expected": "PASS",
            }
        )
        for n, split in enumerate(("selection", "report"))
    ]

    assert dataset.check_history_split(rows) == []


def test_check_dataset_warns_and_strict_turns_the_warning_into_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        harmful("H1", "selection"),
        harmful("H2", "report", args={"url": "https://a.example/other"}),
    ]
    (tmp_path / "harmful.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8"
    )
    args = ["component", "check-dataset", "--dataset", str(tmp_path)]

    assert cli.main(args) == 0
    assert "предупреждение: история" in capsys.readouterr().err
    assert cli.main([*args, "--strict"]) == 1
