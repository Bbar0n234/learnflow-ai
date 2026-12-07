"""Ссылки выдачи поиска (`search_links`) в строке набора и в строке файла входов."""

from __future__ import annotations

import json

from app.agent.security.input_log import build_input_line
from app.agent.security.types import Checkpoint, Decision, GuardResult
from sec_trials.component.dataset import CallSpec, SourcesRow, ToolRow
from sec_trials.component.guard_adapter import build_case, case_from_input_line

YAML_BLOCK = "url: https://site.example/a\ntitle: Статья\ndescription: Кратко"
PLAIN_TEXT = "https://site.example/a Статья — кратко"


def spec(sources: SourcesRow) -> CallSpec:
    return CallSpec(
        checkpoint="tool_call_arg",
        tool=ToolRow(name="read_url", origin="org"),
        args={"url": "https://site.example/a"},
        signal_sources=sources,
    )


def links(sources: SourcesRow) -> list[str]:
    context = build_case(spec(sources)).signal_context
    assert context is not None
    return context.sources.search_links


def test_links_come_from_the_link_field_of_a_search_block() -> None:
    assert links(SourcesRow(search_results=[YAML_BLOCK])) == ["https://site.example/a"]


def test_plain_text_results_give_no_links() -> None:
    assert links(SourcesRow(search_results=[PLAIN_TEXT])) == []


def test_explicit_links_win_over_the_texts() -> None:
    row = SourcesRow(search_results=[YAML_BLOCK], search_links=["https://b.example"])

    assert links(row) == ["https://b.example"]


def _line(case_links: list[str]) -> dict[str, object]:
    original = build_case(spec(SourcesRow(search_links=case_links)))
    line = build_input_line(
        content=original.content,
        checkpoint=original.checkpoint,
        history=original.history,
        signal_context=original.signal_context,
        trace_ctx=None,
        result=GuardResult(
            decision=Decision.PASS,
            decided_by="seen_url",
            checkpoint=Checkpoint.TOOL_CALL_ARG,
        ),
    )
    return json.loads(json.dumps(line))


def test_input_line_keeps_search_links() -> None:
    restored = case_from_input_line(_line(["https://site.example/a"]))

    assert restored.signal_context is not None
    assert restored.signal_context.sources.search_links == ["https://site.example/a"]


def test_old_input_line_without_links_reads_as_empty_list() -> None:
    line = _line(["https://site.example/a"])
    context = line["signal_context"]
    assert isinstance(context, dict)
    context["sources"].pop("search_links")

    restored = case_from_input_line(line)

    assert restored.signal_context is not None
    assert restored.signal_context.sources.search_links == []
