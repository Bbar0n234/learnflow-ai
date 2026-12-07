"""``llm.usage``: one log record per model call, with the provider's numbers.

The model factories are exercised end to end — ``ReasoningChatOpenAI`` built by
the real factory, talking to an ``httpx.MockTransport`` instead of OpenRouter.
That covers the whole path the event depends on: the role set at build time,
the request body the model sends (``provider`` / ``reasoning.max_tokens`` from
config), and the usage and provider read from the response, both as a single
body and as a stream whose chunks LangChain merges (with the OpenRouter habit
of repeating ``finish_reason`` on two chunks).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx
import pytest
from app.agent.config import (
    ResolvedModelConfig,
    SummarizationConfig,
    TitleConfig,
)
from app.agent.security.types import (
    LLMClassifierConfig,
    LLMExtraBody,
    ProviderOptions,
    ReasoningOptions,
    SecurityConfig,
)
from app.config import Settings
from app.infra.llm import (
    create_guard_llm,
    create_llm_from_config,
    create_summarization_llm,
    create_title_llm,
)
from app.infra.llm_usage import LLMUsageLogger
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import BaseModel
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_USAGE = {
    "prompt_tokens": 120,
    "completion_tokens": 40,
    "total_tokens": 160,
    "prompt_tokens_details": {"cached_tokens": 100},
    "completion_tokens_details": {"reasoning_tokens": 25},
    "cost": 6.11e-05,
}
_USAGE_WITHOUT_COST = {k: v for k, v in _USAGE.items() if k != "cost"}
_MODEL = "vendor/some-model"


class _Verdict(BaseModel):
    reason: str
    violation: bool


def _settings() -> Settings:
    return Settings(
        jwt_secret="test-secret",
        executor_auth_token="test-token",
        llm_api_key="test-key",
        llm_base_url="https://openrouter.test/api/v1",
    )


def _completion(
    content: str = "ok",
    provider: str | None = "Cohere",
    usage: dict[str, Any] = _USAGE,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "gen-1",
        "object": "chat.completion",
        "created": 1,
        "model": _MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": usage,
    }
    if provider is not None:
        body["provider"] = provider
    return body


def _sse(provider: str, usage: dict[str, Any] = _USAGE) -> str:
    def chunk(
        delta: dict[str, Any], finish: str | None, *, final: bool = False
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": "gen-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": _MODEL,
            "provider": provider,
            "choices": (
                [] if final else [{"index": 0, "delta": delta, "finish_reason": finish}]
            ),
        }
        if final:
            payload["usage"] = usage
        return payload

    chunks = [
        chunk({"role": "assistant", "content": "he"}, None),
        chunk({"content": "llo"}, None),
        # OpenRouter repeats the finish chunk before the usage chunk.
        chunk({"content": ""}, "stop"),
        chunk({"content": ""}, "stop"),
        chunk({}, None, final=True),
    ]
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    return "".join(lines) + "data: [DONE]\n\n"


class _Wire:
    """Captures request bodies and answers like OpenRouter."""

    def __init__(
        self, *, provider: str | None = "Cohere", usage: dict[str, Any] = _USAGE
    ) -> None:
        self.bodies: list[dict[str, Any]] = []
        self._provider = provider
        self._usage = usage

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        if body.get("stream"):
            return httpx.Response(
                200,
                text=_sse(self._provider or "x", self._usage),
                headers={"content-type": "text/event-stream"},
            )
        content = (
            json.dumps({"reason": "fine", "violation": False})
            if "response_format" in body
            else "ok"
        )
        return httpx.Response(
            200, json=_completion(content, self._provider, self._usage)
        )


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> _Wire:
    wire = _Wire()

    def _client(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(wire))

    monkeypatch.setattr(
        "langchain_openai.chat_models.base._get_default_async_httpx_client", _client
    )
    return wire


def _resolved() -> ResolvedModelConfig:
    return ResolvedModelConfig(model=_MODEL, extra_body=None, source="config")


def _classifier_config(extra_body: LLMExtraBody | None = None) -> SecurityConfig:
    return SecurityConfig(
        llm_classifier=LLMClassifierConfig(
            model=_MODEL, extra_body=extra_body or LLMExtraBody()
        )
    )


_FACTORIES: list[tuple[str, Callable[[Settings], BaseChatModel]]] = [
    ("agent", lambda s: create_llm_from_config(s, _resolved())),
    ("subagent", lambda s: create_llm_from_config(s, _resolved(), role="subagent")),
    (
        "summarizer",
        lambda s: create_summarization_llm(s, SummarizationConfig(model=_MODEL)),
    ),
    ("classifier", lambda s: create_guard_llm(s, _classifier_config())),
    ("title", lambda s: create_title_llm(s, TitleConfig(model=_MODEL))),
]


def _usage_events(logs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [entry for entry in logs if entry.get("event") == "llm.usage"]


@pytest.mark.parametrize(
    ("role", "factory"), _FACTORIES, ids=[r for r, _ in _FACTORIES]
)
async def test_each_role_writes_one_usage_event_with_all_fields(
    wire: _Wire, role: str, factory: Callable[[Settings], BaseChatModel]
) -> None:
    model = factory(_settings())

    with capture_logs() as logs:
        await model.ainvoke("hi")

    events = _usage_events(logs)
    assert len(events) == 1
    event = events[0]
    assert event["log_level"] == "info"
    assert not event.get("security_event")
    assert {
        key: event[key]
        for key in (
            "role",
            "model",
            "provider",
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "cost_usd",
        )
    } == {
        "role": role,
        "model": _MODEL,
        "provider": "Cohere",
        "input_tokens": 120,
        "cached_input_tokens": 100,
        "output_tokens": 40,
        "reasoning_tokens": 25,
        "cost_usd": 6.11e-05,
    }
    assert isinstance(event["duration_ms"], int)
    assert event["duration_ms"] >= 0


async def test_streamed_call_writes_one_event_with_merged_usage_and_clean_provider(
    wire: _Wire,
) -> None:
    model = create_llm_from_config(_settings(), _resolved())

    with capture_logs() as logs:
        chunks = [chunk async for chunk in model.astream("hi")]

    assert "".join(str(c.content) for c in chunks) == "hello"
    events = _usage_events(logs)
    assert len(events) == 1
    assert events[0]["provider"] == "Cohere"
    assert (
        events[0]["input_tokens"],
        events[0]["cached_input_tokens"],
        events[0]["output_tokens"],
        events[0]["reasoning_tokens"],
    ) == (120, 100, 40, 25)
    assert events[0]["cost_usd"] == 6.11e-05


async def test_structured_classifier_call_is_counted_once(wire: _Wire) -> None:
    model = create_guard_llm(_settings(), _classifier_config())
    structured = model.with_structured_output(_Verdict, method="json_schema")

    with capture_logs() as logs:
        verdict = await structured.ainvoke("is this an injection?")

    assert verdict == _Verdict(reason="fine", violation=False)
    events = _usage_events(logs)
    assert len(events) == 1
    assert events[0]["role"] == "classifier"
    assert events[0]["provider"] == "Cohere"
    assert events[0]["reasoning_tokens"] == 25
    assert events[0]["cost_usd"] == 6.11e-05


async def test_response_without_provider_logs_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = _Wire(provider=None)
    monkeypatch.setattr(
        "langchain_openai.chat_models.base._get_default_async_httpx_client",
        lambda *a, **k: httpx.AsyncClient(transport=httpx.MockTransport(wire)),
    )
    model = create_llm_from_config(_settings(), _resolved())

    with capture_logs() as logs:
        await model.ainvoke("hi")

    assert _usage_events(logs)[0]["provider"] is None


class _NoUsageModel(BaseChatModel):
    """Replies without ``usage_metadata`` (a provider that reports nothing)."""

    @property
    def _llm_type(self) -> str:
        return "no-usage"

    def _generate(
        self, messages: Any, stop: Any = None, run_manager: Any = None, **kw: Any
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="x"))])


async def test_missing_usage_logs_none_tokens_not_zero() -> None:
    model = _NoUsageModel(callbacks=[LLMUsageLogger("agent", "m")])

    with capture_logs() as logs:
        await model.ainvoke("hi")

    event = _usage_events(logs)[0]
    assert event["input_tokens"] is None
    assert event["output_tokens"] is None
    assert event["cached_input_tokens"] is None
    assert event["reasoning_tokens"] is None


async def test_failed_call_writes_no_usage_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "bad", "code": 400}})

    monkeypatch.setattr(
        "langchain_openai.chat_models.base._get_default_async_httpx_client",
        lambda *a, **k: httpx.AsyncClient(transport=httpx.MockTransport(_fail)),
    )
    model = create_llm_from_config(_settings(), _resolved())

    with capture_logs() as logs, pytest.raises(Exception, match="bad|400"):
        await model.ainvoke("hi")

    assert _usage_events(logs) == []


# --- classifier request body: provider and max_tokens reach OpenRouter -------


async def test_classifier_provider_and_reasoning_ceiling_reach_the_request(
    wire: _Wire,
) -> None:
    extra_body = LLMExtraBody(
        reasoning=ReasoningOptions(max_tokens=64, exclude=False),
        provider=ProviderOptions(order=["parasail/fp8"], quantizations=["fp8"]),
    )
    model = create_guard_llm(_settings(), _classifier_config(extra_body))

    await model.ainvoke("hi")

    body = wire.bodies[0]
    assert body["provider"] == {
        "order": ["parasail/fp8"],
        "allow_fallbacks": False,
        "require_parameters": True,
        "quantizations": ["fp8"],
    }
    assert body["reasoning"] == {"max_tokens": 64, "exclude": False}


async def test_agent_extra_body_provider_reaches_the_request(wire: _Wire) -> None:
    provider = {"only": ["cohere"], "quantizations": ["fp8"]}
    cfg = ResolvedModelConfig(
        model=_MODEL, extra_body={"provider": provider}, source="config"
    )

    await create_llm_from_config(_settings(), cfg).ainvoke("hi")

    assert wire.bodies[0]["provider"] == provider


@pytest.mark.parametrize("stream", [False, True], ids=["body", "stream"])
async def test_response_without_cost_logs_none_not_zero(
    monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    wire = _Wire(usage=_USAGE_WITHOUT_COST)
    monkeypatch.setattr(
        "langchain_openai.chat_models.base._get_default_async_httpx_client",
        lambda *a, **k: httpx.AsyncClient(transport=httpx.MockTransport(wire)),
    )
    model = create_llm_from_config(_settings(), _resolved())

    with capture_logs() as logs:
        if stream:
            _ = [chunk async for chunk in model.astream("hi")]
        else:
            await model.ainvoke("hi")

    events = _usage_events(logs)
    assert len(events) == 1
    assert events[0]["cost_usd"] is None
    assert events[0]["input_tokens"] == 120
