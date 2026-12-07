"""Security events of the guard — the decision log of every checkpoint.

The guard is the only writer: adapters and services do not repeat these
events. User, thread and project come from contextvars.

* ``tool_call_arg`` — every decision: ``agent.egress.allowed`` /
  ``agent.egress.denied``, with the call's target cut to 200 characters and
  the hash, length and domain of the full target.
* ``state_change`` — every decision: ``agent.state_change.allowed`` /
  ``agent.state_change.denied``.
* ``tool_result`` / ``mcp_metadata`` — a pass writes nothing; a classifier
  block writes ``agent.guard.input.classifier_injection``, a signal
  ``agent.guard.input.deterministic_hit``.
* a check that did not happen — ``agent.guard.degraded`` with the decision
  actually taken.

No event carries a credential. A target is masked by what it holds, not by
who decided: when the target — as written or decoded — holds a key or one of
the deployment's secrets, the event gets a mask in its place, on a pass as
on a refusal, whether the credentials signal, the denial limit, the fail
mode or the classifier decided. The reason of an outbound decision is the
classifier's own text and may quote the call, so it is masked the same way.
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
from app.agent.security.detectors.credentials import (
    CREDENTIALS_SIGNAL,
    CredentialFinder,
)
from app.agent.security.detectors.decoding import build_call_view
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

# Written in place of a target or a reason that holds credentials.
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


def _named_target(call: CheckedCall) -> str | None:
    args = call.args
    if isinstance(args.get("section_id"), str):
        return str(args["section_id"])
    if isinstance(args.get("skill_name"), str) and isinstance(args.get("key"), str):
        return f"{args['skill_name']}/{args['key']}"
    if isinstance(args.get("key"), str):
        return str(args["key"])
    return None


def state_change_target(call: CheckedCall) -> str:
    """Section id, memory key or ``<skill>/<key>`` of a state-changing call."""
    named = _named_target(call)
    return canonical_args(call.args) if named is None else named


def _holds_credentials(
    credentials: CredentialFinder | None,
    *,
    text: str | None = None,
    call: CheckedCall | None = None,
) -> bool:
    """Whether a text, or the arguments of a call, hold a credential.

    Read the way the credentials signal reads a call: every string as
    written and decoded. Content with more encoded strings than the decoding
    budget covers counts as holding one — what was not read is not written
    to the log either.
    """
    if credentials is None:
        return False
    view = build_call_view(text or "", SignalContext(call=call))
    return view.decode_budget_exhausted or credentials.found_in(view.all_texts())


def _shown_reason(reason: str, credentials: CredentialFinder | None) -> str:
    """The reason as the event shows it: masked when it quotes a credential."""
    if reason and _holds_credentials(credentials, text=reason):
        return TARGET_MASK_CREDENTIALS
    return reason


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
    credentials: CredentialFinder | None = None,
) -> None:
    """Write ``agent.egress.allowed`` or ``agent.egress.denied``.

    ``credentials`` — what counts as a credential: a target or a reason that
    holds one is masked, whatever the decision and whoever made it.
    """
    call = _call_of(signal_context)
    origin = call.origin
    server_host = origin.host if origin else ""
    target_kind, target = egress_target(call, search_tools)
    target_domain = url_host(target) if target_kind == TARGET_KIND_URL else server_host
    shown_target = target[:TARGET_MAX_CHARS]
    # A target of the ``args`` kind is the arguments themselves: they are
    # read string by string, as JSON escaping could split a secret.
    in_target = (
        _holds_credentials(credentials, call=call)
        if target_kind == TARGET_KIND_ARGS
        else _holds_credentials(credentials, text=target)
    )
    if in_target or result.decided_by == _DENIED_FOR_CREDENTIALS:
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
            "reason": _shown_reason(result.reason, credentials),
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
    result: GuardResult,
    signal_context: SignalContext | None,
    *,
    credentials: CredentialFinder | None = None,
) -> None:
    """Write ``agent.state_change.allowed`` or ``agent.state_change.denied``.

    The target and the reason are masked like those of an egress decision.
    """
    call = _call_of(signal_context)
    named = _named_target(call)
    target = state_change_target(call)
    in_target = (
        _holds_credentials(credentials, call=call)
        if named is None
        else _holds_credentials(credentials, text=named)
    )
    shown_target = TARGET_MASK_CREDENTIALS if in_target else target[:TARGET_MAX_CHARS]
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
            "reason": _shown_reason(result.reason, credentials),
            "tool": call.tool,
            "tool_call_id": call.tool_call_id,
            "in_subagent": call.in_subagent,
            "target": shown_target,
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
