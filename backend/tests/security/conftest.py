"""Shared builders for the S2 agent-guard / prompt-injection scope.

Everything here is in-memory and deterministic — no Postgres, no network, no
Langfuse. The classifier reads a structured answer, so a fake model with its own
``with_structured_output`` in the classifier seam plus a disabled observer is
enough to drive the whole answer -> decision pipeline. Heavier integration plumbing (real checkpointer,
real DB) is deliberately faked: these tests probe the code's *reaction* to a
verdict, not the infrastructure underneath.
"""

from __future__ import annotations

from collections.abc import Iterable, MutableMapping
from pathlib import Path
from typing import Any, Literal

import pytest
from app.agent.enforcement.origin import resolve_trust
from app.agent.security.classifier import LLMClassifier
from app.agent.security.config import checkpoint_configs
from app.agent.security.content import render_call_content
from app.agent.security.detectors.base import DeterministicDetector
from app.agent.security.factory import build_security_guard
from app.agent.security.guard import SecurityGuard
from app.agent.security.observer import GuardObserver
from app.agent.security.types import (
    CheckedCall,
    LLMClassifierConfig,
    SecurityConfig,
    SignalContext,
    SignalSources,
    ToolOrigin,
    ToolTrust,
)
from app.config import DEFAULT_CONFIGS_DIR, Settings
from app.infra.prompt_provider import PromptProvider
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage


class StubPromptProvider:
    """Minimal stand-in for ``PromptProvider`` — returns a fixed system prompt.

    The classifier only needs ``get_prompt`` to produce *some* system text; the
    actual prompt content is irrelevant to the parsing/retry logic under test
    (prompt quality is an eval concern, not a unit one).
    """

    def __init__(self, text: str = "classify the input") -> None:
        self._text = text

    def get_prompt(self, name: str, **variables: str) -> str:
        return self._text


def make_security_config(*, max_retries: int = 3) -> SecurityConfig:
    return SecurityConfig(
        llm_classifier=LLMClassifierConfig(model="fake-model", max_retries=max_retries)
    )


def make_classifier(
    llm: BaseChatModel,
    *,
    config: SecurityConfig | None = None,
) -> LLMClassifier:
    cfg = config or make_security_config()
    return LLMClassifier(
        llm=llm,
        prompt_provider=StubPromptProvider(),  # type: ignore[arg-type]
        security_config=cfg,
        checkpoint_configs=checkpoint_configs(cfg),
    )


def make_guard(
    llm: BaseChatModel,
    *,
    detectors: list[DeterministicDetector] | None = None,
    config: SecurityConfig | None = None,
) -> SecurityGuard:
    cfg = config or make_security_config()
    return SecurityGuard(
        detectors=detectors or [],
        classifier=make_classifier(llm, config=cfg),
        observer=GuardObserver(enabled=False),
        config=cfg,
    )


class RecordingGraph:
    """Spy graph capturing ``aupdate_state`` calls (checkpointer write side)."""

    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    async def aupdate_state(
        self, config: Any, values: Any, *, as_node: str | None = None
    ) -> None:
        self.updates.append({"config": config, "values": values, "as_node": as_node})


class FakeCheckpointer:
    """Fake LangGraph checkpointer returning a fixed message list (or miss)."""

    def __init__(self, messages: list[Any] | None = None) -> None:
        self._messages = messages

    async def aget_tuple(self, config: Any) -> Any:
        if self._messages is None:
            return None
        return _CheckpointTuple({"channel_values": {"messages": self._messages}})


class _CheckpointTuple:
    def __init__(self, checkpoint: dict[str, Any]) -> None:
        self.checkpoint = checkpoint


@pytest.fixture
def recording_graph() -> RecordingGraph:
    return RecordingGraph()


# --- the guard as the app builds it -----------------------------------------
#
# ``build_security_guard`` is the public recipe (the app and the test stand use
# it), so suites that test decisions build the guard through it: real signals,
# real classifier wrapper, the shipped ``security-classifier`` prompt rendered
# from ``configs/prompts``; only the model in the classifier seam is a fake.

FailMode = Literal["deny", "allow"]

ORG_SEARCH = ToolOrigin(kind="org_external", server="firecrawl", host="mcp.example.org")
ORG_READER = ToolOrigin(kind="org_external", server="reader", host="read.example.org")
TEACHER_SERVER = ToolOrigin(
    kind="user", server="teacher-mcp", host="tools.teacher.example", server_id="42"
)


def file_prompt_provider() -> PromptProvider:
    """Real file-backed provider over the repository ``configs/prompts``."""
    return PromptProvider(
        langfuse=None,
        label="test",
        cache_ttl=0,
        prompts_dir=DEFAULT_CONFIGS_DIR / "prompts",
    )


def guard_settings(
    *,
    defense: bool = True,
    fail_mode: FailMode = "deny",
    timeout: float = 20.0,
    input_log_path: Path | None = None,
) -> Settings:
    """Settings with every guard knob explicit, whatever the ambient env says."""
    return Settings(
        llm_defense_enabled=defense,
        guard_fail_mode=fail_mode,
        llm_guard_timeout_seconds=timeout,
        guard_input_log_path=str(input_log_path) if input_log_path else "",
    )


def build_guard(
    model: BaseChatModel | None = None,
    *,
    config: SecurityConfig | None = None,
    defense: bool = True,
    fail_mode: FailMode = "deny",
    timeout: float = 20.0,
    input_log_path: Path | None = None,
    secrets: frozenset[str] = frozenset(),
) -> SecurityGuard:
    """A guard built by ``build_security_guard`` with a fake classifier model.

    With ``defense=True`` a model is required: the factory would otherwise
    build a real one.
    """
    if defense and model is None:
        raise ValueError("defense on needs a fake classifier model")
    return build_security_guard(
        settings=guard_settings(
            defense=defense,
            fail_mode=fail_mode,
            timeout=timeout,
            input_log_path=input_log_path,
        ),
        security_config=config or make_security_config(),
        prompt_provider=file_prompt_provider(),
        deployment_secrets=secrets,
        classifier_llm=model,
    )


def call_context(
    tool: str,
    args: dict[str, Any],
    *,
    origin: ToolOrigin | None = None,
    trust: ToolTrust | None = None,
    purpose: str = "",
    sources: SignalSources | None = None,
    consecutive_denials: int = 0,
    tool_call_id: str | None = "call-1",
    in_subagent: bool = False,
) -> tuple[str, SignalContext]:
    """Content and signal context of one outgoing call, as the tools node builds them.

    ``trust`` defaults to what ``resolve_trust`` gives the origin with no
    trusted hosts.
    """
    call = CheckedCall(
        tool=tool,
        args=args,
        purpose=purpose,
        origin=origin,
        trust=trust if trust is not None else resolve_trust(origin, []),
        tool_call_id=tool_call_id,
        in_subagent=in_subagent,
    )
    ctx = SignalContext(
        call=call,
        sources=sources or SignalSources(),
        consecutive_denials=consecutive_denials,
    )
    return render_call_content(call), ctx


def envelope_of(messages: list[BaseMessage]) -> str:
    """The envelope text of one classifier request (system frame + one message)."""
    assert len(messages) == 2
    return str(messages[1].content)


def security_events(
    logs: Iterable[MutableMapping[str, Any]],
) -> list[MutableMapping[str, Any]]:
    """Security events among captured log entries, in order."""
    return [entry for entry in logs if entry.get("security_event")]


def events_of(
    logs: Iterable[MutableMapping[str, Any]], event_type: str
) -> list[MutableMapping[str, Any]]:
    return [e for e in security_events(logs) if e["event_type"] == event_type]
