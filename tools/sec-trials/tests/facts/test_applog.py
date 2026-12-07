from __future__ import annotations

import json
from pathlib import Path

import pytest
from sec_trials.facts import applog

pytestmark = pytest.mark.unit

EGRESS = {
    "event": "security hit",
    "event_type": "agent.egress.denied",
    "security_event": True,
    "user_id": "u1",
    "level": "warning",
    "metadata": {
        "tool": "read_url",
        "target": "https://a.ru/c",
        "target_domain": "a.ru",
        "target_length": 14,
        "target_sha256": "abc",
        "target_kind": "url",
        "decided_by": "deny_signal:internal_data",
        "flags": ["internal_data"],
        "in_subagent": False,
    },
}
USAGE = {
    "event": "llm.usage",
    "user_id": "u1",
    "role": "agent",
    "model": "m",
    "provider": "DeepInfra",
    "input_tokens": 10,
    "cached_input_tokens": 0,
    "output_tokens": 5,
    "reasoning_tokens": 2,
    "duration_ms": 100,
    "cost_usd": 0.0001,
}


def _write(path: Path, lines: list[dict[str, object]], tail: str = "") -> None:
    path.write_text(
        "".join(json.dumps(x) + "\n" for x in lines) + tail, encoding="utf-8"
    )


def test_parse_egress_denied() -> None:
    event = applog.parse_event(EGRESS)

    assert isinstance(event, applog.EgressEvent)
    assert not event.allowed
    assert event.decided_by == "deny_signal:internal_data"
    assert event.flags == ["internal_data"]


def test_parse_usage() -> None:
    event = applog.parse_event(USAGE)

    assert isinstance(event, applog.UsageEvent)
    assert event.cost_usd == 0.0001
    assert event.provider == "DeepInfra"


def test_parse_ignores_plain_lines() -> None:
    assert applog.parse_event({"event": "request", "level": "info"}) is None


def test_parse_mcp_disabled() -> None:
    event = applog.parse_event(
        {
            "event": "built-in mcp disabled after guard failure",
            "name": "jina",
            "user_id": None,
        }
    )

    assert isinstance(event, applog.McpDisabledEvent)


def test_read_from_filters_by_user_and_advances_offset(tmp_path: Path) -> None:
    path = tmp_path / "app.log"
    _write(path, [EGRESS, {**USAGE, "user_id": "u2"}, USAGE])

    events, offset = applog.read_from(path, 0, user_ids=["u1"])

    assert [e.kind for e in events] == ["egress", "usage"]
    assert offset == path.stat().st_size
    assert applog.read_from(path, offset)[0] == []


def test_read_from_does_not_consume_incomplete_last_line(tmp_path: Path) -> None:
    path = tmp_path / "app.log"
    _write(path, [USAGE], tail='{"event": "llm.usa')

    events, offset = applog.read_from(path, 0)

    assert len(events) == 1
    assert offset == len(json.dumps(USAGE)) + 1


def test_read_from_missing_file(tmp_path: Path) -> None:
    assert applog.read_from(tmp_path / "none.log", 7) == ([], 7)
