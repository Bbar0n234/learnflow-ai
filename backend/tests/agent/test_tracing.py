"""Unit: ``AgentRunTracer`` / ``AgentRunSpan`` — fail-safe Langfuse wrapper.

Tracing must never break the agent stream: when disabled it yields a no-op span,
and every method swallows backend errors. We assert that observable contract —
disabled run yields a usable no-op handle, and span methods do not raise even
when the underlying observation throws — without asserting Langfuse internals.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.agent.tracing import AgentRunSpan, AgentRunTracer


class _RaisingSpan:
    """Fake observation whose every method raises — exercises fail-safe paths."""

    trace_id = "trace-xyz"
    id = "obs-1"

    def update(self, **kwargs: Any) -> None:
        raise RuntimeError("langfuse down")


class _RecordingSpan:
    """Fake observation that records the exact kwargs of each call.

    Lets the positive contract assert the precise Langfuse payload the span emits
    (update output) — not just that it did not raise.
    """

    trace_id = "trace-xyz"
    id = "obs-1"

    def __init__(self) -> None:
        self.update_calls: list[dict[str, Any]] = []

    def update(self, **kwargs: Any) -> None:
        self.update_calls.append(kwargs)


# --- positive contract: enabled span emits the expected Langfuse payload ----


@pytest.mark.unit
def test_set_output_updates_span_output() -> None:
    rec = _RecordingSpan()
    span = AgentRunSpan(rec, None, enabled=True)

    span.set_output("final text")

    assert rec.update_calls == [{"output": "final text"}]


# --- disabled tracer --------------------------------------------------------


@pytest.mark.unit
def test_disabled_tracer_yields_noop_span_without_trace_id() -> None:
    tracer = AgentRunTracer(enabled=False)

    with tracer.run(
        content="hi",
        user_id=uuid.uuid4(),
        thread_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
    ) as span:
        assert span.trace_id is None
        assert span.callback_handler is None
        # No-op methods must not raise.
        span.set_output("anything")


# --- fail-safe span methods -------------------------------------------------


@pytest.mark.unit
def test_set_output_suppresses_backend_error() -> None:
    span = AgentRunSpan(_RaisingSpan(), None, enabled=True)

    span.set_output("final text")  # must not raise


@pytest.mark.unit
def test_trace_id_proxies_underlying_span() -> None:
    span = AgentRunSpan(_RaisingSpan(), "handler", enabled=True)

    assert span.trace_id == "trace-xyz"
    assert span.callback_handler == "handler"
