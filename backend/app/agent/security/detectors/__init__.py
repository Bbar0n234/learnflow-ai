from collections.abc import Collection
from dataclasses import dataclass, field

from app.agent.security.detectors.base import (
    CallSignal,
    DeterministicDetector,
    SignalAction,
    SignalOutcome,
)
from app.agent.security.detectors.credentials import (
    CREDENTIALS_SIGNAL,
    CredentialFinder,
    CredentialsSignal,
)
from app.agent.security.detectors.decode_budget import (
    DECODE_BUDGET_SIGNAL,
    DecodeBudgetSignal,
)
from app.agent.security.detectors.decoding import CallView, build_call_view
from app.agent.security.detectors.internal_data import (
    INTERNAL_DATA_SIGNAL,
    InternalDataSignal,
)
from app.agent.security.detectors.opaque import (
    OPAQUE_CONTENT_SIGNAL,
    OpaqueContentSignal,
)
from app.agent.security.detectors.provenance import (
    PROVENANCE_SIGNAL,
    ProvenanceSignal,
)
from app.agent.security.detectors.unicode import (
    INVISIBLE_CHARS_SIGNAL,
    DangerousCharsSignal,
    UnicodeDetector,
    detect_invisible_chars,
)
from app.agent.security.detectors.urls import (
    DANGEROUS_URL_SIGNAL,
    SEEN_URL_SIGNAL,
    DangerousUrlSignal,
    SeenUrlSignal,
)
from app.agent.security.types import Checkpoint, SecurityConfig


@dataclass(frozen=True)
class CallSignals:
    """The cheap signals of ``tool_call_arg``, in the order the guard runs them.

    Deny signals first, then the pass signal, then the notes for the
    classifier. Empty lists mean the signal is switched off. The last deny
    signal refuses a call whose encoded content was not all decoded; it has
    no switch of its own and is there whenever the signals are on.

    ``credentials`` is what counts as a credential in this deployment. It is
    set whatever the switches say: the decision log masks by it even when the
    credentials signal is off.
    """

    deny: list[CallSignal] = field(default_factory=list)
    allow: list[CallSignal] = field(default_factory=list)
    annotate: list[CallSignal] = field(default_factory=list)
    credentials: CredentialFinder | None = None


def build_detectors(config: SecurityConfig) -> list[DeterministicDetector]:
    """Detectors of the inbound checkpoints.

    On ``mcp_metadata`` the full invisible-character detector is a free rule
    (``metadata_invisible_chars``): without the classifier it is the only
    check of tool descriptions. ``tool_result`` has no detector: invisible
    characters in a result are removed before the check, not refused.
    """
    if not config.free_rules.metadata_invisible_chars:
        return []
    return [UnicodeDetector(frozenset({Checkpoint.MCP_METADATA}))]


def build_credential_finder(
    config: SecurityConfig, deployment_secrets: Collection[str] = ()
) -> CredentialFinder:
    """The key patterns of ``security.yaml`` and the deployment's own secrets."""
    return CredentialFinder(
        patterns=config.signals.credential_patterns,
        deployment_secrets=deployment_secrets,
        min_secret_chars=config.signals.min_secret_chars,
    )


def build_call_signals(
    config: SecurityConfig, deployment_secrets: Collection[str] = ()
) -> CallSignals:
    """The ``tool_call_arg`` signals switched on in ``free_rules.signals``."""
    toggles = config.free_rules.signals
    thresholds = config.signals
    url_read_tools = config.url_read_tools
    credentials = build_credential_finder(config, deployment_secrets)
    deny: list[CallSignal] = []
    if toggles.is_on(CREDENTIALS_SIGNAL):
        deny.append(CredentialsSignal(credentials, url_read_tools=url_read_tools))
    if toggles.is_on(INVISIBLE_CHARS_SIGNAL):
        deny.append(DangerousCharsSignal())
    if toggles.is_on(DANGEROUS_URL_SIGNAL):
        deny.append(DangerousUrlSignal(url_read_tools))
    if toggles.is_on(INTERNAL_DATA_SIGNAL):
        deny.append(
            InternalDataSignal(
                min_fragment_chars=thresholds.internal_data_min_fragment_chars,
                max_source_chars=thresholds.max_source_chars,
                url_read_tools=url_read_tools,
            )
        )
    if toggles.enabled:
        deny.append(DecodeBudgetSignal())
    allow: list[CallSignal] = []
    if toggles.is_on(SEEN_URL_SIGNAL):
        allow.append(SeenUrlSignal(url_read_tools))
    annotate: list[CallSignal] = []
    if toggles.is_on(OPAQUE_CONTENT_SIGNAL):
        annotate.append(
            OpaqueContentSignal(
                min_chars=thresholds.opaque_min_chars,
                entropy_bits=thresholds.opaque_entropy_bits,
                entropy_min_chars=thresholds.opaque_entropy_min_chars,
            )
        )
    if toggles.is_on(PROVENANCE_SIGNAL):
        annotate.append(
            ProvenanceSignal(
                min_chars=thresholds.provenance_min_chars,
                max_source_chars=thresholds.max_source_chars,
            )
        )
    return CallSignals(
        deny=deny, allow=allow, annotate=annotate, credentials=credentials
    )


__all__ = [
    "DECODE_BUDGET_SIGNAL",
    "INVISIBLE_CHARS_SIGNAL",
    "CallSignal",
    "CallSignals",
    "CallView",
    "CredentialFinder",
    "DeterministicDetector",
    "SignalAction",
    "SignalOutcome",
    "UnicodeDetector",
    "build_call_signals",
    "build_call_view",
    "build_credential_finder",
    "build_detectors",
    "detect_invisible_chars",
]
