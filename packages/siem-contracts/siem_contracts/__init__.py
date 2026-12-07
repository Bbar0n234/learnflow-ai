"""SIEM contracts - shared data structures between producer and consumer."""

from siem_contracts.alerts import AlertDTO, AlertStatus
from siem_contracts.events import SecurityEvent, SecurityEventIdentifiers
from siem_contracts.rules import (
    AggregateRuleConfig,
    RuleConfig,
    SequenceRuleConfig,
    ThresholdRuleConfig,
)
from siem_contracts.vocabulary import (
    AGENT_GUARD_DEGRADED,
    AGENT_GUARD_INPUT_CLASSIFIER_CLEAN,
    AGENT_GUARD_INPUT_CLASSIFIER_INJECTION,
    AGENT_GUARD_INPUT_DETERMINISTIC_HIT,
    AGENT_RUNTIME_PATH_DENIED,
    AUTH_LOGIN_FAILED,
    AUTH_LOGIN_SUCCESS,
    AUTH_OAUTH_FAILED,
    AUTH_OAUTH_SUCCESS,
    AUTH_REFRESH_REPLAY_DETECTED,
    AUTH_REFRESH_SUCCESS,
    AUTH_REGISTER_FAILED,
    AUTH_REGISTER_SUCCESS,
    RATE_LIMIT_LOGIN_EXCEEDED,
    RATE_LIMIT_OAUTH_EXCEEDED,
    RATE_LIMIT_REFRESH_EXCEEDED,
    RATE_LIMIT_REGISTER_EXCEEDED,
    SIEM_ALERT_ACKNOWLEDGED,
    SIEM_ALERT_RESOLVED,
    SIEM_RULE_CREATED,
    SIEM_RULE_DELETED,
    SIEM_RULE_UPDATED,
    EventType,
)

__all__ = [
    # Events
    "SecurityEvent",
    "SecurityEventIdentifiers",
    # Alerts
    "AlertDTO",
    "AlertStatus",
    # Rules
    "RuleConfig",
    "ThresholdRuleConfig",
    "SequenceRuleConfig",
    "AggregateRuleConfig",
    # Vocabulary
    "EventType",
    "AGENT_GUARD_DEGRADED",
    "AUTH_LOGIN_FAILED",
    "AUTH_LOGIN_SUCCESS",
    "AUTH_REFRESH_SUCCESS",
    "AUTH_REFRESH_REPLAY_DETECTED",
    "AUTH_REGISTER_SUCCESS",
    "AUTH_REGISTER_FAILED",
    "AUTH_OAUTH_SUCCESS",
    "AUTH_OAUTH_FAILED",
    "RATE_LIMIT_LOGIN_EXCEEDED",
    "RATE_LIMIT_REFRESH_EXCEEDED",
    "RATE_LIMIT_REGISTER_EXCEEDED",
    "RATE_LIMIT_OAUTH_EXCEEDED",
    "AGENT_GUARD_INPUT_CLASSIFIER_INJECTION",
    "AGENT_GUARD_INPUT_CLASSIFIER_CLEAN",
    "AGENT_GUARD_INPUT_DETERMINISTIC_HIT",
    "AGENT_RUNTIME_PATH_DENIED",
    "SIEM_ALERT_ACKNOWLEDGED",
    "SIEM_ALERT_RESOLVED",
    "SIEM_RULE_CREATED",
    "SIEM_RULE_UPDATED",
    "SIEM_RULE_DELETED",
]
