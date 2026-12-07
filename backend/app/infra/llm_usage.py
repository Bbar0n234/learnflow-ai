"""Per-call ``llm.usage`` log event.

One regular structlog record per model call (not a security event) with the
token counts the provider reported. Langfuse prices a call from the same
numbers, but only the log carries them without a Langfuse round-trip — the
trial runner sums them to track spend.

The event is written by a callback handler attached to the chat model when it
is built (``app.infra.llm._build_chat_model``), not at the ``ainvoke`` call
sites: ``on_llm_end`` fires exactly once per model call whether the response
arrived as one body or as a stream that LangGraph assembled from chunks, and a
new call site (a structured-output wrapper, another node) cannot forget it.
"""

from __future__ import annotations

import time
from typing import Any, Literal
from uuid import UUID

import structlog
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import LLMResult

logger = structlog.get_logger()

LLMRole = Literal["agent", "subagent", "summarizer", "classifier", "title", "image"]


def _collapse_repeats(value: str) -> str:
    """Undo the string concatenation LangChain applies when stream chunks merge.

    OpenRouter repeats ``finish_reason`` (and with it the stamped ``provider``)
    on more than one stream chunk, and merging chunk metadata appends equal
    strings: ``"StreamLake"`` arrives as ``"StreamLakeStreamLake"``.
    """
    size = len(value)
    for period in range(1, size // 2 + 1):
        if size % period == 0 and value[:period] * (size // period) == value:
            return value[:period]
    return value


def log_llm_usage(
    *,
    role: LLMRole,
    model: str,
    provider: str | None,
    usage: dict[str, Any] | None,
    duration_ms: int,
    cost_usd: float | None = None,
) -> None:
    """Write the ``llm.usage`` record.

    ``usage`` is the canonical LangChain ``usage_metadata`` shape
    (``input_tokens``, ``output_tokens``, ``input_token_details.cache_read``,
    ``output_token_details.reasoning``). Without usage all token fields are
    ``None`` — "the provider did not say" differs from zero tokens.
    ``cost_usd`` is the cost the provider billed for the call (OpenRouter's
    ``usage.cost``); ``None`` when the response carried none.
    """
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    if usage:
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        input_details = usage.get("input_token_details") or {}
        output_details = usage.get("output_token_details") or {}
        cached_input_tokens = input_details.get("cache_read") or 0
        reasoning_tokens = output_details.get("reasoning") or 0

    logger.info(
        "llm.usage",
        role=role,
        model=model,
        provider=provider,
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        duration_ms=duration_ms,
        cost_usd=cost_usd,
    )


class LLMUsageLogger(BaseCallbackHandler):
    """Writes ``llm.usage`` when a model call ends.

    A failed call (``on_llm_error``) writes nothing: no response means no
    reported tokens, and a provider does not bill a failed request.
    """

    # Inline: keeps the caller's contextvars (request id, trace binding) on
    # the log record and avoids a thread hop for a one-line log write.
    run_inline = True

    def __init__(self, role: LLMRole, model: str) -> None:
        self._role = role
        self._model = model
        self._started: dict[UUID, float] = {}

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: Any,
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        self._started[run_id] = time.monotonic()

    def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        self._started[run_id] = time.monotonic()

    def on_llm_error(
        self, error: BaseException, *, run_id: UUID, **kwargs: Any
    ) -> None:
        self._started.pop(run_id, None)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        started = self._started.pop(run_id, None)
        duration_ms = int((time.monotonic() - started) * 1000) if started else 0

        usage: dict[str, Any] | None = None
        provider: str | None = None
        cost_usd: float | None = None
        for generations in response.generations:
            for generation in generations:
                message = getattr(generation, "message", None)
                if not isinstance(message, AIMessage):
                    continue
                if message.usage_metadata and usage is None:
                    usage = dict(message.usage_metadata)
                candidate = message.response_metadata.get("provider")
                if provider is None and isinstance(candidate, str) and candidate:
                    provider = _collapse_repeats(candidate)
                cost = message.response_metadata.get("cost")
                if cost_usd is None and isinstance(cost, int | float):
                    cost_usd = float(cost)

        log_llm_usage(
            role=self._role,
            model=self._model,
            provider=provider,
            usage=usage,
            duration_ms=duration_ms,
            cost_usd=cost_usd,
        )
