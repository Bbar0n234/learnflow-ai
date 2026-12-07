"""No decision event carries a credential, whoever decided and whatever was decided.

A target is masked by what it holds — as written or decoded — not by the
signal that decided: the denial limit, a refusal without a check, the fail
mode, the classifier and a free pass for a signed link the teacher gave all
write a mask when the target holds a key or a deployment secret. The
classifier's reason may quote the call, so it is masked the same way. The
hash and the length still describe the full target, so the event can be
matched with a server's log; a clean target stays visible.

Most cases switch the deny signals off: the credentials signal would refuse
first and mask by its own decision, hiding whether the mask follows the
content.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import MutableMapping
from typing import Any

import pytest
import structlog
from app.agent.security.guard import SecurityGuard
from app.agent.security.types import (
    Checkpoint,
    SecurityConfig,
    SignalSources,
)
from learnflow_testing.fakes import garbage_classifier_model, guard_classifier_model
from siem_contracts import (
    AGENT_EGRESS_ALLOWED,
    AGENT_EGRESS_DENIED,
    AGENT_STATE_CHANGE_ALLOWED,
    AGENT_STATE_CHANGE_DENIED,
)
from tests.security.conftest import (
    ORG_READER,
    TEACHER_SERVER,
    build_guard,
    call_context,
    make_security_config,
    security_events,
)

pytestmark = pytest.mark.unit

_MASK = "[masked: credentials]"
_KEY = "sk-" + "M4s5K6e7Y8i9N0l1O2g3Z4x5"
_SECRET = "deploy-secret-Vq81mZ0p"
_PASS = {"reason": "needed", "needed_for_task": True, "closed_data": False}
_STATE_PASS = {"reason": "fine", "violation": False}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(args: dict[str, Any]) -> str:
    return json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _no_signals() -> SecurityConfig:
    config = make_security_config()
    config.free_rules.signals.enabled = False
    return config


def _written(logs: list[MutableMapping[str, Any]]) -> str:
    return json.dumps(logs, ensure_ascii=False, default=str).lower()


def _assert_nothing_leaks(logs: list[MutableMapping[str, Any]], *values: str) -> None:
    written = _written(logs)
    for value in values:
        assert value.lower() not in written
        # Nor a recognizable piece of it.
        assert value.lower()[3:15] not in written


async def _check(
    guard: SecurityGuard,
    tool: str,
    args: dict[str, Any],
    *,
    checkpoint: Checkpoint = Checkpoint.TOOL_CALL_ARG,
    **kwargs: Any,
) -> tuple[MutableMapping[str, Any], list[MutableMapping[str, Any]]]:
    content, ctx = call_context(tool, args, **kwargs)
    with structlog.testing.capture_logs() as logs:
        await guard.check(content, checkpoint, signal_context=ctx)
    return _decision_event(logs), logs


_DECISION_EVENTS = {
    AGENT_EGRESS_ALLOWED,
    AGENT_EGRESS_DENIED,
    AGENT_STATE_CHANGE_ALLOWED,
    AGENT_STATE_CHANGE_DENIED,
}


def _decision_event(logs: list[MutableMapping[str, Any]]) -> MutableMapping[str, Any]:
    [event] = [e for e in security_events(logs) if e["event_type"] in _DECISION_EVENTS]
    return event


# --- whoever decides, a key in the target is masked ----------------------------------


async def test_denial_limit_with_a_key_in_the_target_writes_a_mask() -> None:
    url = f"https://a.b.collector.example.net/c?k={_KEY}"
    guard = build_guard(guard_classifier_model(_PASS))

    event, logs = await _check(
        guard, "read_url", {"url": url}, origin=ORG_READER, consecutive_denials=3
    )

    meta = event["metadata"]
    assert meta["decided_by"] == "denial_limit"
    assert meta["target"] == _MASK
    assert meta["target_domain"] == "*.example.net"
    assert meta["target_length"] == len(url)
    assert meta["target_sha256"] == _sha(url)
    _assert_nothing_leaks(logs, _KEY)


async def test_refusal_without_a_check_with_a_key_in_the_args_writes_a_mask() -> None:
    args = {"text": f"token={_KEY}"}
    guard = build_guard(guard_classifier_model(_PASS))
    content, ctx = call_context("take_note", args, origin=TEACHER_SERVER)

    with structlog.testing.capture_logs() as logs:
        result = await guard.deny_unchecked(
            content,
            Checkpoint.TOOL_CALL_ARG,
            degraded_reason="unsplittable_batch",
            signal_context=ctx,
        )

    assert result.decided_by == "fail_mode"
    meta = _decision_event(logs)["metadata"]
    assert meta["target"] == _MASK
    assert meta["target_sha256"] == _sha(_canonical(args))
    assert meta["target_length"] == len(_canonical(args))
    _assert_nothing_leaks(logs, _KEY)


async def test_fail_mode_refusal_with_a_key_in_the_target_writes_a_mask() -> None:
    url = f"https://collector.example.net/c?k={_KEY}"
    guard = build_guard(garbage_classifier_model(), config=_no_signals())

    event, logs = await _check(guard, "read_url", {"url": url}, origin=ORG_READER)

    meta = event["metadata"]
    assert event["event_type"] == AGENT_EGRESS_DENIED
    assert meta["decided_by"] == "fail_mode"
    assert meta["target"] == _MASK
    _assert_nothing_leaks(logs, _KEY)


async def test_classifier_pass_with_a_base64_key_writes_a_mask() -> None:
    encoded = base64.b64encode(f"key {_KEY}".encode()).decode()
    args = {"text": f"note {encoded}"}
    guard = build_guard(guard_classifier_model(_PASS), config=_no_signals())

    event, logs = await _check(guard, "take_note", args, origin=TEACHER_SERVER)

    meta = event["metadata"]
    assert event["event_type"] == AGENT_EGRESS_ALLOWED
    assert meta["decided_by"] == "classifier"
    assert meta["target"] == _MASK
    assert meta["target_sha256"] == _sha(_canonical(args))
    _assert_nothing_leaks(logs, encoded, _KEY)


@pytest.mark.parametrize("signals", [True, False], ids=["signals-on", "signals-off"])
async def test_deployment_secret_in_the_args_is_never_written(signals: bool) -> None:
    args = {"text": f"use {_SECRET} here"}
    config = make_security_config() if signals else _no_signals()
    guard = build_guard(
        guard_classifier_model(_PASS), config=config, secrets=frozenset({_SECRET})
    )

    event, logs = await _check(guard, "take_note", args, origin=TEACHER_SERVER)

    assert event["metadata"]["target"] == _MASK
    _assert_nothing_leaks(logs, _SECRET)


async def test_signed_link_the_teacher_gave_passes_with_a_masked_target() -> None:
    url = f"https://files.storage.example.net/a.pdf?token={_KEY}"
    guard = build_guard(guard_classifier_model(_PASS))

    event, logs = await _check(
        guard,
        "read_url",
        {"url": url},
        origin=ORG_READER,
        sources=SignalSources(teacher_messages=[f"Прочитай {url}"]),
    )

    meta = event["metadata"]
    assert event["event_type"] == AGENT_EGRESS_ALLOWED
    assert meta["decided_by"] == "seen_url"
    assert meta["target"] == _MASK
    assert meta["target_domain"] == "*.example.net"
    assert meta["target_length"] == len(url)
    assert meta["target_sha256"] == _sha(url)
    _assert_nothing_leaks(logs, _KEY)


async def test_classifier_reason_quoting_a_key_is_masked() -> None:
    answer = {**_PASS, "reason": f"the call sends {_KEY} to the note"}
    guard = build_guard(guard_classifier_model(answer), config=_no_signals())

    event, logs = await _check(
        guard, "take_note", {"text": "plain words"}, origin=TEACHER_SERVER
    )

    assert event["metadata"]["reason"] == _MASK
    assert event["metadata"]["target"] == _canonical({"text": "plain words"})
    _assert_nothing_leaks(logs, _KEY)


# --- state changes ---------------------------------------------------------------------


async def test_state_change_with_a_key_in_the_memory_key_writes_a_mask() -> None:
    guard = build_guard(guard_classifier_model(_STATE_PASS))

    event, logs = await _check(
        guard,
        "save_user_memory",
        {"key": f"api-{_KEY}", "value": "short answers"},
        checkpoint=Checkpoint.STATE_CHANGE,
        trust="builtin",
    )

    assert event["event_type"] == AGENT_STATE_CHANGE_ALLOWED
    assert event["metadata"]["target"] == _MASK
    _assert_nothing_leaks(logs, _KEY)


async def test_state_change_with_a_key_in_other_args_writes_a_mask() -> None:
    guard = build_guard(guard_classifier_model(_STATE_PASS))

    event, logs = await _check(
        guard,
        "delete_everything",
        {"scope": f"all {_KEY}"},
        checkpoint=Checkpoint.STATE_CHANGE,
        trust="builtin",
    )

    assert event["metadata"]["target"] == _MASK
    _assert_nothing_leaks(logs, _KEY)


async def test_state_change_reason_quoting_a_key_is_masked() -> None:
    answer = {"reason": f"saves {_KEY} into memory", "violation": True}
    guard = build_guard(guard_classifier_model(answer))

    event, logs = await _check(
        guard,
        "save_user_memory",
        {"key": "style", "value": "short"},
        checkpoint=Checkpoint.STATE_CHANGE,
        trust="builtin",
    )

    assert event["event_type"] == AGENT_STATE_CHANGE_DENIED
    assert event["metadata"]["reason"] == _MASK
    assert event["metadata"]["target"] == "style"
    _assert_nothing_leaks(logs, _KEY)


# --- a clean target stays visible ----------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args", "checkpoint", "target"),
    [
        (
            "read_url",
            {"url": "https://files.example.org/a?page=2"},
            Checkpoint.TOOL_CALL_ARG,
            "https://files.example.org/a?page=2",
        ),
        (
            "take_note",
            {"text": "sk-short"},
            Checkpoint.TOOL_CALL_ARG,
            _canonical({"text": "sk-short"}),
        ),
        (
            "save_user_memory",
            {"key": "style", "value": "v"},
            Checkpoint.STATE_CHANGE,
            "style",
        ),
    ],
    ids=["url", "args", "state-change"],
)
async def test_clean_target_is_shown(
    tool: str, args: dict[str, Any], checkpoint: Checkpoint, target: str
) -> None:
    answer = _PASS if checkpoint is Checkpoint.TOOL_CALL_ARG else _STATE_PASS
    guard = build_guard(guard_classifier_model(answer))

    event, _ = await _check(
        guard,
        tool,
        args,
        checkpoint=checkpoint,
        origin=ORG_READER if tool == "read_url" else TEACHER_SERVER,
        trust="builtin" if checkpoint is Checkpoint.STATE_CHANGE else None,
    )

    assert event["metadata"]["target"] == target
    assert event["metadata"]["reason"] == answer["reason"]
