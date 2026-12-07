"""The ``LLM_DEFENSE_ENABLED`` kill-switch: env surface, prompt, startup.

The toggle only attaches or detaches the classifier; prompt fragments do not
depend on it. This file covers the env surface, that the composed system
prompt keeps its structure, and that startup validation of built-in MCP
servers keeps filtering unreachable servers with the classifier off.

Everything here reads the real ``configs/`` files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from app import main as main_module
from app.agent.config import MCPServerConfig, load_prompt_fragments
from app.agent.prompt_builder import build_system_message
from app.agent.security.types import Checkpoint, Decision
from app.config import Settings
from app.infra.prompt_provider import PromptProvider
from learnflow_testing.fakes import StubGuard

_CONFIGS_DIR = Path(__file__).resolve().parents[3] / "configs"


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """No ambient toggle (the Makefile sources .env before pytest)."""
    monkeypatch.delenv("LLM_DEFENSE_ENABLED", raising=False)
    return monkeypatch


@pytest.fixture
def prompt_provider() -> PromptProvider:
    """Real file-backed provider over ``configs/prompts`` (no Langfuse)."""
    return PromptProvider(
        langfuse=None, label="test", cache_ttl=0, prompts_dir=_CONFIGS_DIR / "prompts"
    )


def _render(provider: PromptProvider) -> str:
    fragments = load_prompt_fragments()
    return build_system_message(
        provider,
        fragments,
        ks_index="KS index",
        skills_index="SK index",
        custom_instructions="be concise",
        user_memory_index="UM index",
        user_installed_mcp_tools=[{"name": "search", "description": "third-party"}],
    )


# --- env surface ------------------------------------------------------------


@pytest.mark.unit
def test_defense_is_enabled_by_default(clean_env: pytest.MonkeyPatch) -> None:
    # Dev behaves as before the kill-switch; production opts out explicitly, so
    # forgetting the .env line costs nothing but the toggle's benefit.
    assert Settings().llm_defense_enabled is True


@pytest.mark.unit
@pytest.mark.parametrize("value", ["false", "0", "False"])
def test_documented_off_values_disable_the_defense(
    clean_env: pytest.MonkeyPatch, value: str
) -> None:
    clean_env.setenv("LLM_DEFENSE_ENABLED", value)

    assert Settings().llm_defense_enabled is False


# --- composed system prompt -------------------------------------------------


@pytest.mark.unit
def test_system_prompt_keeps_its_structural_sections(
    prompt_provider: PromptProvider,
) -> None:
    rendered = _render(prompt_provider)

    for tag in (
        "<knowledge_sphere>",
        "<available_skills>",
        "<custom_instructions>",
        "<user_memory>",
        "<user_installed_mcp_tools>",
    ):
        assert tag in rendered
    assert "third-party" in rendered
    assert "You are LearnFlowAI" in rendered
    # No slot went unfilled: an unsubstituted placeholder would reach the model
    # verbatim (Langfuse compiles unknown variables into the text as-is).
    assert "{{" not in rendered


# --- startup validation of built-in MCP servers -----------------------------
#
# The guard is always built; with the defense off it has no classifier and
# passes what the deterministic rules leave undecided (``classifier_off``). The
# remote fetch and the "any error disables the server" fallback stay
# unconditional: turning the defense off must not quietly turn off the
# network-level filter with it.
# ``fetch_remote_metadata`` is imported into ``app.main``'s namespace, so the
# network seam is replaced there (same idiom as
# ``tests/personalization/test_mcp_server_service.py``).


def _builtin_server(name: str = "firecrawl") -> dict[str, MCPServerConfig]:
    return {
        name: MCPServerConfig(
            enabled=True,
            transport="http",
            url="https://mcp.example.com",
            allowed_tools=["search"],
        )
    }


def _stub_fetch(monkeypatch: pytest.MonkeyPatch, *, fails: bool = False) -> None:
    async def _fetch(*_args: Any, **_kwargs: Any) -> list[dict[str, str]]:
        if fails:
            raise ConnectionError("remote MCP unreachable")
        return [{"name": "search", "description": "web search"}]

    monkeypatch.setattr(main_module, "fetch_remote_metadata", _fetch)


@pytest.mark.unit
async def test_builtin_mcp_defense_off_still_drops_an_unreachable_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch, fails=True)

    disabled = await main_module._validate_builtin_mcp(
        _builtin_server(),
        guard=StubGuard(decided_by="classifier_off"),  # type: ignore[arg-type]
        timeout=5,
    )

    assert disabled == {"firecrawl"}


@pytest.mark.unit
async def test_builtin_mcp_defense_off_keeps_a_reachable_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch)

    disabled = await main_module._validate_builtin_mcp(
        _builtin_server(),
        guard=StubGuard(decided_by="classifier_off"),  # type: ignore[arg-type]
        timeout=5,
    )

    assert disabled == set()


@pytest.mark.unit
async def test_builtin_mcp_defense_on_drops_a_server_the_guard_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch)
    guard = StubGuard(Decision.BLOCK)

    disabled = await main_module._validate_builtin_mcp(
        # StubGuard duck-types SecurityGuard.check; the parameter is annotated
        # with the concrete class, so mypy needs the same waiver the other
        # guard suites use.
        _builtin_server(),
        guard=guard,  # type: ignore[arg-type]
        timeout=5,
    )

    assert disabled == {"firecrawl"}
    # Same fetched metadata that the defense-off case let through: the guard's
    # decision is what drops the server.
    assert [checkpoint for _, checkpoint in guard.calls] == [Checkpoint.MCP_METADATA]


@pytest.mark.unit
async def test_builtin_mcp_defense_on_keeps_a_server_the_guard_clears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch)
    guard = StubGuard(Decision.PASS)

    disabled = await main_module._validate_builtin_mcp(
        # StubGuard duck-types SecurityGuard.check; the parameter is annotated
        # with the concrete class, so mypy needs the same waiver the other
        # guard suites use.
        _builtin_server(),
        guard=guard,  # type: ignore[arg-type]
        timeout=5,
    )

    assert disabled == set()
    assert len(guard.calls) == 1
