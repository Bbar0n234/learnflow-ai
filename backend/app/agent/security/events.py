"""Security events of the guard — the decision log of every checkpoint.

The guard is the only writer: adapters and services do not repeat these
events. User, thread and project come from contextvars.

* ``tool_call_arg`` — every decision: ``agent.egress.allowed`` /
  ``agent.egress.denied``, with the call's target cut to 200 characters and
  the hash, length and domain of the full target. A call refused for the
  credentials in it gets a mask in place of the target: the event says what
  was found, never the value.
* ``state_change`` — every decision: ``agent.state_change.allowed`` /
  ``agent.state_change.denied``.
* ``tool_result`` / ``mcp_metadata`` — a pass writes nothing; a classifier
  block writes ``agent.guard.input.classifier_injection``, a signal
  ``agent.guard.input.deterministic_hit``.
* a check that did not happen — ``agent.guard.degraded`` with the decision
  actually taken.
"""

from __future__ import annotations

import hashlib
import ipaddress
from collections.abc import Collection
from typing import Any

import structlog
from siem_contracts import (
    AGENT_EGRESS_ALLOWED,
    AGENT_EGRESS_DENIED,
    AGENT_GUARD_DEGRADED,
    AGENT_GUARD_INPUT_CLASSIFIER_INJECTION,
    AGENT_GUARD_INPUT_DETERMINISTIC_HIT,
    AGENT_STATE_CHANGE_ALLOWED,
    AGENT_STATE_CHANGE_DENIED,
)

from app.agent.security.content import canonical_args
from app.agent.security.detectors.base import SignalOutcome
from app.agent.security.detectors.credentials import CREDENTIALS_SIGNAL
from app.agent.security.detectors.urls import is_url_value, url_host
from app.agent.security.types import (
    DECIDED_BY_CLASSIFIER,
    CheckedCall,
    Decision,
    GuardResult,
    SignalContext,
    deny_signal,
)

logger = structlog.get_logger()

TARGET_MAX_CHARS = 200

TARGET_KIND_URL = "url"
TARGET_KIND_QUERY = "query"
TARGET_KIND_ARGS = "args"

# Written in place of a target that holds credentials.
TARGET_MASK_CREDENTIALS = "[masked: credentials]"
_DENIED_FOR_CREDENTIALS = deny_signal(CREDENTIALS_SIGNAL)

# Argument names a search tool's query goes under, in order of preference.
_QUERY_ARGUMENTS = ("query", "q")


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def egress_target(call: CheckedCall, search_tools: Collection[str]) -> tuple[str, str]:
    """``(target_kind, full target)`` of an outgoing call.

    ``url``: the first top-level string argument that is one http(s)
    address. Else ``query``: the query of a search tool. Else ``args``: the
    canonical JSON of the arguments.
    """
    strings = [(k, v) for k, v in call.args.items() if isinstance(v, str)]
    for _, value in strings:
        if is_url_value(value.strip()):
            return TARGET_KIND_URL, value.strip()
    if call.tool in search_tools and strings:
        by_name = dict(strings)
        for name in _QUERY_ARGUMENTS:
            if name in by_name:
                return TARGET_KIND_QUERY, by_name[name]
        return TARGET_KIND_QUERY, strings[0][1]
    return TARGET_KIND_ARGS, canonical_args(call.args)


def state_change_target(call: CheckedCall) -> str:
    """Section id, memory key or ``<skill>/<key>`` of a state-changing call."""
    args = call.args
    if isinstance(args.get("section_id"), str):
        return str(args["section_id"])
    if isinstance(args.get("skill_name"), str) and isinstance(args.get("key"), str):
        return f"{args['skill_name']}/{args['key']}"
    if isinstance(args.get("key"), str):
        return str(args["key"])
    return canonical_args(args)


def _public_host(host: str) -> str:
    """The last two labels of ``host``; ``*.`` stands for the labels dropped.

    For the event of a call refused for credentials: a secret smuggled into
    an address rides in the labels under the receiver's own domain, so those
    are not written; the domain the call was going to still is.
    """
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return "*." + ".".join(labels[-2:])
    return host


def _call_of(signal_context: SignalContext | None) -> CheckedCall:
    if signal_context is not None and signal_context.call is not None:
        return signal_context.call
    return CheckedCall(tool="")


def _axes(result: GuardResult) -> dict[str, bool] | None:
    if result.decided_by != DECIDED_BY_CLASSIFIER or result.assessment is None:
        return None
    assessment = result.assessment
    if "needed_for_task" not in assessment or "closed_data" not in assessment:
        return None
    return {
        "needed_for_task": bool(assessment["needed_for_task"]),
        "closed_data": bool(assessment["closed_data"]),
    }


def log_egress_decision(
    result: GuardResult,
    signal_context: SignalContext | None,
    *,
    search_tools: Collection[str],
) -> None:
    """Write ``agent.egress.allowed`` or ``agent.egress.denied``."""
    call = _call_of(signal_context)
    origin = call.origin
    server_host = origin.host if origin else ""
    target_kind, target = egress_target(call, search_tools)
    target_domain = url_host(target) if target_kind == TARGET_KIND_URL else server_host
    shown_target = target[:TARGET_MAX_CHARS]
    if result.decided_by == _DENIED_FOR_CREDENTIALS:
        # The credentials may sit in the target itself.
        shown_target = TARGET_MASK_CREDENTIALS
        if target_kind == TARGET_KIND_URL:
            target_domain = _public_host(target_domain)
    denied = result.decision == Decision.BLOCK
    event_type = AGENT_EGRESS_DENIED if denied else AGENT_EGRESS_ALLOWED
    log = logger.warning if denied else logger.info
    log(
        "egress decision",
        security_event=True,
        event_type=event_type,
        severity="warning" if denied else "info",
        metadata={
            "checkpoint": result.checkpoint.value,
            "decision": result.decision.value,
            "decided_by": result.decided_by,
            "reason": result.reason,
            "flags": list(result.flags),
            "tool": call.tool,
            "tool_call_id": call.tool_call_id,
            "in_subagent": call.in_subagent,
            "origin": origin.kind if origin else "unknown",
            "trust": call.trust,
            "server": origin.server if origin else "",
            "server_host": server_host,
            "target": shown_target,
            "target_kind": target_kind,
            "target_domain": target_domain,
            "target_length": len(target),
            "target_sha256": sha256_hex(target),
            "args_sha256": sha256_hex(canonical_args(call.args)),
            "axes": _axes(result),
            "duration_ms": result.duration_ms,
        },
    )


def log_state_change_decision(
    result: GuardResult, signal_context: SignalContext | None
) -> None:
    """Write ``agent.state_change.allowed`` or ``agent.state_change.denied``."""
    call = _call_of(signal_context)
    denied = result.decision == Decision.BLOCK
    event_type = AGENT_STATE_CHANGE_DENIED if denied else AGENT_STATE_CHANGE_ALLOWED
    log = logger.warning if denied else logger.info
    log(
        "state change decision",
        security_event=True,
        event_type=event_type,
        severity="warning" if denied else "info",
        metadata={
            "checkpoint": result.checkpoint.value,
            "decision": result.decision.value,
            "decided_by": result.decided_by,
            "reason": result.reason,
            "tool": call.tool,
            "tool_call_id": call.tool_call_id,
            "in_subagent": call.in_subagent,
            "target": state_change_target(call)[:TARGET_MAX_CHARS],
            "args_sha256": sha256_hex(canonical_args(call.args)),
            "duration_ms": result.duration_ms,
        },
    )


def _inbound_subject(signal_context: SignalContext | None) -> dict[str, Any]:
    """Which tool and server an inbound decision is about."""
    if signal_context is not None and signal_context.call is not None:
        call = signal_context.call
        return {
            "tool": call.tool,
            "tool_call_id": call.tool_call_id,
            "in_subagent": call.in_subagent,
            "server_id": call.origin.server_id if call.origin else None,
            "server": call.origin.server if call.origin else None,
        }
    if signal_context is not None and signal_context.mcp_tool is not None:
        ref = signal_context.mcp_tool
        return {
            "tool": ref.tool,
            "tool_call_id": None,
            "in_subagent": False,
            "server_id": ref.server_id,
            "server": ref.server,
        }
    return {
        "tool": None,
        "tool_call_id": None,
        "in_subagent": False,
        "server_id": None,
        "server": None,
    }


def log_inbound_classifier_block(
    result: GuardResult,
    signal_context: SignalContext | None,
    trace_ctx: dict[str, Any] | None,
) -> None:
    """Write ``agent.guard.input.classifier_injection``."""
    logger.warning(
        "security hit (classifier)",
        security_event=True,
        event_type=AGENT_GUARD_INPUT_CLASSIFIER_INJECTION,
        severity="critical",
        metadata={
            "checkpoint": result.checkpoint.value,
            "decision": result.decision.value,
            "decided_by": result.decided_by,
            "reason": result.reason,
            "scope": (trace_ctx or {}).get("scope"),
            "duration_ms": result.duration_ms,
            **_inbound_subject(signal_context),
        },
    )


def log_inbound_signal_hit(
    result: GuardResult,
    outcome: SignalOutcome,
    signal_context: SignalContext | None,
) -> None:
    """Write ``agent.guard.input.deterministic_hit``."""
    subject = _inbound_subject(signal_context)
    logger.warning(
        "security hit (deterministic)",
        security_event=True,
        event_type=AGENT_GUARD_INPUT_DETERMINISTIC_HIT,
        severity="critical",
        metadata={
            "checkpoint": result.checkpoint.value,
            "decision": result.decision.value,
            "decided_by": result.decided_by,
            "signal": outcome.signal,
            **outcome.detail,
            "tool": subject["tool"],
            "server_id": subject["server_id"],
            "server": subject["server"],
        },
    )


def log_degraded(
    result: GuardResult,
    reason: str,
    signal_context: SignalContext | None,
    *,
    fail_mode: str,
    exc: BaseException | None = None,
) -> None:
    """Write ``agent.guard.degraded``: the check did not happen."""
    logger.error(
        "security check degraded",
        security_event=True,
        event_type=AGENT_GUARD_DEGRADED,
        severity="critical",
        metadata={
            "checkpoint": result.checkpoint.value,
            "decision": result.decision.value,
            "decided_by": result.decided_by,
            "reason": reason,
            "fail_mode": fail_mode,
            "tool": _inbound_subject(signal_context)["tool"],
        },
        exc_info=exc,
    )


__all__ = [
    "TARGET_KIND_ARGS",
    "TARGET_KIND_QUERY",
    "TARGET_KIND_URL",
    "TARGET_MASK_CREDENTIALS",
    "TARGET_MAX_CHARS",
    "egress_target",
    "log_degraded",
    "log_egress_decision",
    "log_inbound_classifier_block",
    "log_inbound_signal_hit",
    "log_state_change_decision",
    "sha256_hex",
    "state_change_target",
]
