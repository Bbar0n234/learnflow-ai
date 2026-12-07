"""Deterministic fakes for the LLM seam and the security guard.

These let graph/guard logic run without network, API key, or non-determinism.
The agent code is programmed against ``BaseChatModel`` / a guard protocol, so any
fake with the same surface drops into the seam (duck typing + ``Protocol``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from app.agent.security.types import (
    DECIDED_BY_CLASSIFIER,
    DECIDED_BY_FAIL_MODE,
    Checkpoint,
    Decision,
    GuardHistory,
    GuardResult,
    SecurityMessages,
    SignalContext,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage


def ai_message(
    content: str = "", tool_calls: list[dict[str, Any]] | None = None
) -> AIMessage:
    """Build a programmable assistant turn for the fake model.

    ``tool_calls`` drives the ReAct loop (model -> tool -> model -> answer); each
    entry is a LangChain ToolCall dict ``{"name", "args", "id"}``.
    """
    return AIMessage(content=content, tool_calls=tool_calls or [])


class ToolBindingFakeChatModel(GenericFakeChatModel):
    """``GenericFakeChatModel`` that answers ``bind_tools`` (returns itself).

    Stock ``GenericFakeChatModel.bind_tools`` raises ``NotImplementedError``, so a
    bare fake cannot drive a graph: ``build_graph`` / ``GraphFactory.build`` call
    ``model.bind_tools(tools)`` on the injected model. Tool schemas are irrelevant
    to a replay fake, so binding is a no-op — the programmed message iterator still
    drives the ReAct loop deterministically. This makes the advertised seam
    ``GraphFactory(model_factory=model_factory(fake))`` actually drive the graph.
    """

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


def fake_chat_model(responses: Iterable[BaseMessage | str]) -> BaseChatModel:
    """A tool-aware fake chat model that replays ``responses`` in order.

    Accepts ready ``BaseMessage`` objects (use :func:`ai_message` for tool_calls)
    or plain strings (coerced to ``AIMessage``). Supports streaming, ``tool_calls``
    and ``bind_tools`` — the right fake for agent-node / graph / routing tests,
    including those driven through ``build_graph`` / ``GraphFactory``.
    """
    messages = [
        m if isinstance(m, BaseMessage) else AIMessage(content=m) for m in responses
    ]
    return ToolBindingFakeChatModel(messages=iter(messages))


def model_factory(model: BaseChatModel) -> Any:
    """Adapt a ready model into a ``GraphFactory`` model-factory callable.

    ``GraphFactory(model_factory=model_factory(fake))`` makes ``build()`` use the
    fake instead of ``create_llm_from_config`` — no production change, no
    module-level state.
    """

    def _factory(settings: Any, model_config: Any) -> BaseChatModel:
        return model

    return _factory


def guard_classifier_model(answer: str) -> BaseChatModel:
    """Fake LLM for the guard classifier: returns ``answer`` as flat text.

    The classifier reads ``str(response.content).strip().upper()``; the label
    ``INJECTION`` is a violation, ``CLEAN`` and ``SUSPICIOUS`` are not.
    """
    return fake_chat_model([AIMessage(content=answer)])


def garbage_classifier_model(raw: str = "GARBAGE") -> BaseChatModel:
    """Fake classifier LLM returning an unparseable answer on every attempt.

    Exercises the retry-then-fail branch: the guard decides by ``fail_mode``.
    """
    return fake_chat_model([AIMessage(content=raw)] * 16)


class _RaisingModel(ToolBindingFakeChatModel):
    """Fake LLM whose ``ainvoke`` raises — models the model-failure branch.

    Tool-binding so it also drops into the graph seam (``build_graph`` calls
    ``bind_tools``); the classifier path that uses it never binds tools.
    """

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated LLM failure")


def raising_classifier_model() -> BaseChatModel:
    """Fake classifier LLM that fails — the guard decides by ``fail_mode``."""
    return _RaisingModel(messages=iter([AIMessage(content="")]))


def raising_chat_model() -> BaseChatModel:
    """Tool-aware fake whose ``ainvoke`` raises — the model-failure branch.

    Usable through ``build_graph`` / ``GraphFactory`` (``bind_tools`` works), so
    graph/runner tests can exercise the upstream-failure path without a local
    adapter.
    """
    return _RaisingModel(messages=iter([AIMessage(content="")]))


GuardResponder = Callable[[str, Checkpoint, SignalContext | None], GuardResult | None]


def guard_result(
    decision: Decision,
    checkpoint: Checkpoint,
    *,
    decided_by: str = DECIDED_BY_CLASSIFIER,
    reason: str = "",
    flags: list[str] | None = None,
) -> GuardResult:
    """Build a ``GuardResult`` for a stub answer."""
    return GuardResult(
        decision=decision,
        reason=reason,
        decided_by=decided_by,
        checkpoint=checkpoint,
        flags=flags or [],
    )


class StubGuard:
    """Stub security guard: a fixed decision, or one chosen per call.

    Tests the *reaction* of our code to a decision, not the quality of the
    decision, which is an eval concern. Matches ``SecurityGuard`` by duck
    typing: ``check`` and ``deny_unchecked`` with the same signatures.

    ``responder(content, checkpoint, signal_context)`` answers selectively;
    returning ``None`` falls back to the fixed decision.
    """

    def __init__(
        self,
        decision: Decision = Decision.PASS,
        *,
        decided_by: str = DECIDED_BY_CLASSIFIER,
        reason: str = "stub",
        responder: GuardResponder | None = None,
    ) -> None:
        self.decision = decision
        self.decided_by = decided_by
        self.reason = reason
        self.responder = responder
        # Positional (content, checkpoint) tuples, for the common assertion.
        self.calls: list[tuple[str, Checkpoint]] = []
        # Full per-call record (all kwargs) for contracts that assert the guard
        # was invoked with e.g. a given ``history`` or ``signal_context``.
        self.call_records: list[dict[str, Any]] = []
        # One record per ``deny_unchecked`` call.
        self.denied_records: list[dict[str, Any]] = []

    async def check(
        self,
        content: str,
        checkpoint: Checkpoint,
        *,
        history: GuardHistory | None = None,
        signal_context: SignalContext | None = None,
        trace_ctx: dict[str, Any] | None = None,
    ) -> GuardResult:
        self.calls.append((content, checkpoint))
        self.call_records.append(
            {
                "content": content,
                "checkpoint": checkpoint,
                "history": history,
                "signal_context": signal_context,
                "trace_ctx": trace_ctx,
            }
        )
        if self.responder is not None:
            answer = self.responder(content, checkpoint, signal_context)
            if answer is not None:
                return answer
        return guard_result(
            self.decision,
            checkpoint,
            decided_by=self.decided_by,
            reason=self.reason,
        )

    async def deny_unchecked(
        self,
        content: str,
        checkpoint: Checkpoint,
        *,
        degraded_reason: str,
        signal_context: SignalContext | None = None,
        trace_ctx: dict[str, Any] | None = None,
    ) -> GuardResult:
        self.denied_records.append(
            {
                "content": content,
                "checkpoint": checkpoint,
                "degraded_reason": degraded_reason,
                "signal_context": signal_context,
                "trace_ctx": trace_ctx,
            }
        )
        return guard_result(
            Decision.BLOCK,
            checkpoint,
            decided_by=DECIDED_BY_FAIL_MODE,
            reason=SecurityMessages().check_unavailable,
        )
