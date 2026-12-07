"""Build a ``SecurityGuard`` from settings and configuration — app and test stand alike."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

import structlog
from langchain_core.language_models import BaseChatModel

from app.agent.config import MCPServerConfig
from app.agent.security.classifier import LLMClassifier
from app.agent.security.config import checkpoint_configs, disabled_free_rules
from app.agent.security.detectors import build_call_signals, build_detectors
from app.agent.security.guard import SecurityGuard
from app.agent.security.input_log import GuardInputLog, JsonlGuardInputLog
from app.agent.security.observer import GuardObserver
from app.agent.security.types import SecurityConfig
from app.config import Settings
from app.infra.llm import create_guard_llm
from app.infra.prompt_provider import PromptProvider

logger = structlog.get_logger()


def collect_deployment_secrets(
    settings: Settings, mcp_servers: Mapping[str, MCPServerConfig]
) -> frozenset[str]:
    """The deployment's own secrets, which no tool call may carry out.

    An explicit list, not every secret-looking field: the app's API keys and
    signing secrets plus the keys of the built-in MCP servers. Empty values
    are dropped; short ones are dropped by the credentials signal.
    """
    values = [
        settings.llm_api_key,
        settings.jwt_secret,
        settings.oauth_yandex_client_secret,
        settings.oauth_google_client_secret,
        settings.oauth_github_client_secret,
        settings.langfuse_secret_key,
        settings.mcp_encryption_key,
        settings.executor_auth_token,
    ]
    values.extend(
        os.environ.get(server.api_key_env, "")
        for server in mcp_servers.values()
        if server.api_key_env
    )
    return frozenset(value for value in values if value)


def build_security_guard(
    *,
    settings: Settings,
    security_config: SecurityConfig,
    prompt_provider: PromptProvider,
    deployment_secrets: frozenset[str] = frozenset(),
    classifier_llm: BaseChatModel | None = None,
    langfuse_enabled: bool = False,
) -> SecurityGuard:
    """Assemble the guard; the classifier is attached only when defense is on.

    ``classifier_llm`` replaces the model built from
    ``security_config.llm_classifier`` (tests and the stand pass a fake).
    ``deployment_secrets`` feed the credentials signal. The fail mode, the
    time limit of one check and the input log path come from ``settings``.
    Every free rule switched off in ``security.yaml`` is reported at build
    time: a protection must not go missing unnoticed.
    """
    for rule in disabled_free_rules(security_config):
        logger.warning("security free rule disabled", rule=rule)
    classifier: LLMClassifier | None = None
    if settings.llm_defense_enabled:
        llm = classifier_llm or create_guard_llm(settings, security_config)
        classifier = LLMClassifier(
            llm=llm,
            prompt_provider=prompt_provider,
            security_config=security_config,
            checkpoint_configs=checkpoint_configs(security_config),
        )
    input_log: GuardInputLog | None = None
    if settings.guard_input_log_path:
        input_log = JsonlGuardInputLog(Path(settings.guard_input_log_path))
    return SecurityGuard(
        detectors=build_detectors(security_config),
        classifier=classifier,
        observer=GuardObserver(enabled=langfuse_enabled),
        config=security_config,
        call_signals=build_call_signals(security_config, deployment_secrets),
        fail_mode=settings.guard_fail_mode,
        timeout_seconds=settings.llm_guard_timeout_seconds,
        input_log=input_log,
    )


__all__ = ["build_security_guard", "collect_deployment_secrets"]
