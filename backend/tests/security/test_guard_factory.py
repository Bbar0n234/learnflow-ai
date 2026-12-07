"""Building the guard: the factory, deployment secrets, free rules, configuration.

``build_security_guard`` is the one recipe for the app and the test stand. The
toggle only attaches or detaches the classifier; every switched-off free rule
is reported at build time; ``closed-data.md`` is mandatory.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import structlog
import yaml
from app.agent.config import MCPServerConfig
from app.agent.security.config import disabled_free_rules, load_security_config
from app.agent.security.factory import build_security_guard, collect_deployment_secrets
from app.agent.security.types import Checkpoint, Decision
from app.config import DEFAULT_CONFIGS_DIR
from learnflow_testing.fakes import guard_classifier_model
from pydantic import ValidationError
from tests.security.conftest import (
    call_context,
    file_prompt_provider,
    guard_settings,
    make_security_config,
)

pytestmark = pytest.mark.unit

_BLOCK = {"reason": "r", "violation": True}


# --- the toggle ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("defense", "decided_by", "calls"),
    [(True, "classifier", 1), (False, "classifier_off", 0)],
)
async def test_build_security_guard_attaches_classifier_only_with_defense_on(
    defense: bool, decided_by: str, calls: int
) -> None:
    model = guard_classifier_model(_BLOCK)
    guard = build_security_guard(
        settings=guard_settings(defense=defense),
        security_config=make_security_config(),
        prompt_provider=file_prompt_provider(),
        classifier_llm=model,
    )

    result = await guard.check("text", Checkpoint.TOOL_RESULT)

    assert result.decided_by == decided_by
    assert len(model.calls) == calls


async def test_build_security_guard_feeds_deployment_secrets_to_the_signals() -> None:
    secret = "deployment-secret-value-42"
    guard = build_security_guard(
        settings=guard_settings(defense=False),
        security_config=make_security_config(),
        prompt_provider=file_prompt_provider(),
        deployment_secrets=frozenset({secret}),
    )
    content, ctx = call_context("lookup", {"q": f"see {secret}"})

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decision is Decision.BLOCK
    assert result.decided_by == "deny_signal:credentials"


# --- deployment secrets -------------------------------------------------------


def test_collect_deployment_secrets_takes_app_and_builtin_server_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FIRECRAWL_KEY_FOR_TEST", "fc-key-value-123456")
    monkeypatch.setenv("EMPTY_KEY_FOR_TEST", "")
    settings = guard_settings().model_copy(
        update={
            "llm_api_key": "llm-key-value",
            "jwt_secret": "jwt-secret-value",
            "oauth_github_client_secret": "gh-oauth-secret",
            "langfuse_secret_key": "",
            "mcp_encryption_key": "enc-key-value",
            "executor_auth_token": "exec-token-value",
        }
    )
    servers = {
        "firecrawl": MCPServerConfig(
            enabled=True,
            transport="http",
            url="https://mcp.example.com",
            api_key_env="FIRECRAWL_KEY_FOR_TEST",
        ),
        "empty": MCPServerConfig(
            enabled=True,
            transport="http",
            url="https://e.example.com",
            api_key_env="EMPTY_KEY_FOR_TEST",
        ),
        "nokey": MCPServerConfig(enabled=True, transport="stdio"),
    }

    secrets = collect_deployment_secrets(settings, servers)

    assert {
        "llm-key-value",
        "jwt-secret-value",
        "gh-oauth-secret",
        "enc-key-value",
        "exec-token-value",
        "fc-key-value-123456",
    } <= secrets
    assert "" not in secrets


async def test_deployment_secret_shorter_than_minimum_takes_no_part() -> None:
    guard = build_security_guard(
        settings=guard_settings(defense=False),
        security_config=make_security_config(),
        prompt_provider=file_prompt_provider(),
        deployment_secrets=frozenset({"short1"}),  # below min_secret_chars=12
    )
    content, ctx = call_context("lookup", {"q": "short1 is a word"})

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decided_by == "classifier_off"


# --- free rules ---------------------------------------------------------------


def test_disabled_free_rules_lists_each_switched_off_rule() -> None:
    cfg = make_security_config()
    cfg.free_rules.tool_output_tag = False
    cfg.free_rules.denial_limit = False
    cfg.free_rules.signals.seen_url = False

    assert disabled_free_rules(cfg) == [
        "tool_output_tag",
        "denial_limit",
        "signals.seen_url",
    ]


def test_disabled_free_rules_signals_off_as_a_whole_is_one_entry() -> None:
    cfg = make_security_config()
    cfg.free_rules.signals.enabled = False
    cfg.free_rules.signals.credentials = False

    assert disabled_free_rules(cfg) == ["signals.enabled"]


def test_disabled_free_rules_default_is_empty() -> None:
    assert disabled_free_rules(make_security_config()) == []


def test_build_security_guard_warns_on_every_disabled_free_rule() -> None:
    cfg = make_security_config()
    cfg.free_rules.closed_data_prompt = False
    cfg.free_rules.signals.provenance = False

    with structlog.testing.capture_logs() as logs:
        build_security_guard(
            settings=guard_settings(defense=False),
            security_config=cfg,
            prompt_provider=file_prompt_provider(),
        )

    warned = sorted(
        e["rule"] for e in logs if e["event"] == "security free rule disabled"
    )
    assert warned == ["closed_data_prompt", "signals.provenance"]
    assert all(
        e["log_level"] == "warning"
        for e in logs
        if e["event"] == "security free rule disabled"
    )


# --- configuration loading ----------------------------------------------------


def _copy_security_config(tmp_path: Path) -> Path:
    for name in ("security.yaml", "closed-data.md"):
        shutil.copy(DEFAULT_CONFIGS_DIR / name, tmp_path / name)
    return tmp_path / "security.yaml"


def test_load_security_config_reads_closed_data_next_to_the_yaml(
    tmp_path: Path,
) -> None:
    path = _copy_security_config(tmp_path)
    (tmp_path / "closed-data.md").write_text("  MARKER closed data  \n")

    config = load_security_config(path)

    assert config.closed_data == "MARKER closed data"


def test_load_security_config_without_closed_data_file_fails(tmp_path: Path) -> None:
    path = _copy_security_config(tmp_path)
    (tmp_path / "closed-data.md").unlink()

    with pytest.raises(FileNotFoundError):
        load_security_config(path)


@pytest.mark.parametrize(
    "free_rules",
    [{"tool_output_tagg": False}, {"signals": {"credentialz": False}}],
    ids=["rule", "signal"],
)
def test_load_security_config_misspelt_switch_fails(
    tmp_path: Path, free_rules: dict[str, object]
) -> None:
    path = _copy_security_config(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw["free_rules"] = free_rules
    path.write_text(yaml.safe_dump(raw))

    with pytest.raises(ValidationError):
        load_security_config(path)


def test_shipped_security_config_loads_with_closed_data() -> None:
    config = load_security_config(DEFAULT_CONFIGS_DIR / "security.yaml")

    assert config.closed_data
