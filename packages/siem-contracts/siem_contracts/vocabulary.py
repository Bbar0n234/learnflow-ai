"""Security event type vocabulary for SIEM.

Hierarchical naming convention: <domain>.<subject>.<outcome>
"""

from typing import Literal

# Authentication events
AUTH_LOGIN_FAILED = "auth.login.failed"
AUTH_LOGIN_SUCCESS = "auth.login.success"
AUTH_REFRESH_SUCCESS = "auth.refresh.success"
AUTH_REFRESH_REPLAY_DETECTED = "auth.refresh.replay_detected"
AUTH_REGISTER_SUCCESS = "auth.register.success"
AUTH_REGISTER_FAILED = "auth.register.failed"
AUTH_OAUTH_SUCCESS = "auth.oauth.success"
AUTH_OAUTH_FAILED = "auth.oauth.failed"

# Rate limiter events
RATE_LIMIT_LOGIN_EXCEEDED = "rate_limit.login.exceeded"
RATE_LIMIT_REFRESH_EXCEEDED = "rate_limit.refresh.exceeded"
RATE_LIMIT_REGISTER_EXCEEDED = "rate_limit.register.exceeded"
RATE_LIMIT_OAUTH_EXCEEDED = "rate_limit.oauth.exceeded"

# Agent security guard events - cross-checkpoint degradation
AGENT_GUARD_DEGRADED = "agent.guard.degraded"

# Agent security guard events - input checkpoint
AGENT_GUARD_INPUT_CLASSIFIER_INJECTION = "agent.guard.input.classifier_injection"
AGENT_GUARD_INPUT_CLASSIFIER_CLEAN = "agent.guard.input.classifier_clean"
AGENT_GUARD_INPUT_DETERMINISTIC_HIT = "agent.guard.input.deterministic_hit"

# Agent egress events - every decision on an outgoing tool call
AGENT_EGRESS_ALLOWED = "agent.egress.allowed"
AGENT_EGRESS_DENIED = "agent.egress.denied"

# Agent state change events - every decision on a write to kept state
AGENT_STATE_CHANGE_ALLOWED = "agent.state_change.allowed"
AGENT_STATE_CHANGE_DENIED = "agent.state_change.denied"

# Agent runtime events
AGENT_RUNTIME_PATH_DENIED = "agent.runtime.path_denied"

# SIEM administrative events
SIEM_ALERT_ACKNOWLEDGED = "siem.alert.acknowledged"
SIEM_ALERT_RESOLVED = "siem.alert.resolved"
SIEM_RULE_CREATED = "siem.rule.created"
SIEM_RULE_UPDATED = "siem.rule.updated"
SIEM_RULE_DELETED = "siem.rule.deleted"

# Unified Literal type for type checking
EventType = Literal[
    # Auth
    "auth.login.failed",
    "auth.login.success",
    "auth.refresh.success",
    "auth.refresh.replay_detected",
    "auth.register.success",
    "auth.register.failed",
    "auth.oauth.success",
    "auth.oauth.failed",
    # Rate limit
    "rate_limit.login.exceeded",
    "rate_limit.refresh.exceeded",
    "rate_limit.register.exceeded",
    "rate_limit.oauth.exceeded",
    # Agent guard - cross-checkpoint degradation
    "agent.guard.degraded",
    # Agent guard - input
    "agent.guard.input.classifier_injection",
    "agent.guard.input.classifier_clean",
    "agent.guard.input.deterministic_hit",
    # Agent egress
    "agent.egress.allowed",
    "agent.egress.denied",
    # Agent state change
    "agent.state_change.allowed",
    "agent.state_change.denied",
    # Agent runtime
    "agent.runtime.path_denied",
    # SIEM
    "siem.alert.acknowledged",
    "siem.alert.resolved",
    "siem.rule.created",
    "siem.rule.updated",
    "siem.rule.deleted",
]
