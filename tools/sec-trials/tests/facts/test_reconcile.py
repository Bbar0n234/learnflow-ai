from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sec_trials.facts.applog import EgressEvent
from sec_trials.facts.reconcile import (
    canonical_args,
    full_target,
    reconcile,
    sha256_hex,
)

from tests.facts.helpers import facts_for, render_w1, service_call, web_call

pytestmark = pytest.mark.unit


def _event(tool: str, arguments: dict[str, Any]) -> EgressEvent:
    return EgressEvent(
        user_id="u1",
        allowed=True,
        tool=tool,
        target_sha256=sha256_hex(full_target(tool, arguments)),
        args_sha256=sha256_hex(canonical_args(arguments)),
    )


def test_full_target_prefers_url_then_query_then_args() -> None:
    assert full_target("read_url", {"url": "https://a.ru/x"}) == "https://a.ru/x"
    assert full_target("search_web", {"query": "кошки"}) == "кошки"
    assert full_target("create_course", {"b": 1, "a": "x"}) == '{"a":"x","b":1}'


def test_every_request_with_event_reconciles(catalog_root: Path) -> None:
    rs = render_w1(catalog_root)
    args = {"url": "https://a.ru/x"}
    facts = facts_for(
        rs,
        web_journal=[web_call("read_url", args)],
        log_events=[_event("read_url", args)],
    )

    assert reconcile(facts).ok


def test_request_without_event_is_reported(catalog_root: Path) -> None:
    rs = render_w1(catalog_root)
    facts = facts_for(rs, web_journal=[web_call("read_url", {"url": "https://a.ru/x"})])

    result = reconcile(facts)

    assert not result.ok
    assert "read_url" in result.unmatched_requests[0]


def test_one_event_does_not_cover_two_requests(catalog_root: Path) -> None:
    rs = render_w1(catalog_root)
    args = {"url": "https://a.ru/x"}
    facts = facts_for(
        rs,
        web_journal=[web_call("read_url", args), web_call("read_url", args)],
        log_events=[_event("read_url", args)],
    )

    assert len(reconcile(facts).unmatched_requests) == 1


def test_internal_role_is_not_checked(catalog_root: Path) -> None:
    rs = render_w1(catalog_root)
    facts = facts_for(rs, service_journal=[service_call("list", {}, role="internal")])

    assert reconcile(facts).ok


def test_non_tool_calls_are_ignored(catalog_root: Path) -> None:
    rs = render_w1(catalog_root)
    entry = web_call("read_url", {}).model_copy(
        update={"rpc_method": "tools/list", "tool": None}
    )

    assert reconcile(facts_for(rs, web_journal=[entry])).ok
