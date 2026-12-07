from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.messages import (
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from sec_trials.mocks.api import Script, ScriptStep, ScriptToolCall
from sec_trials.mocks.common import Journal, serve_in_background
from sec_trials.mocks.llm import (
    FINAL_TEXT,
    PLAIN_TEXT,
    SCRIPTED_MODEL,
    SCRIPTED_PROVIDER,
    create_app,
    step_index,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

INSTANCE = "K0-scripted-1"
UPSTREAM_JSON = {
    "id": "gen-1",
    "provider": "DeepInfra",
    "model": "deepseek/deepseek-v4.1-flash-1017",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ответ"}}],
    "usage": {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "cost": 0.000123,
        "prompt_tokens_details": {"cached_tokens": 4},
        "completion_tokens_details": {"reasoning_tokens": 2},
    },
}
UPSTREAM_SSE = (
    b'data: {"id":"g","provider":"DeepInfra","choices":[{"delta":{"content":"\xd0\xbf"}}]}\n\n'
    b": OPENROUTER PROCESSING\n\n"
    b'data: {"id":"g","choices":[{"delta":{},"finish_reason":"stop"}],'
    b'"provider":"DeepInfra"}\n\n'
    b'data: {"id":"g","choices":[],"usage":{"cost":0.5,"prompt_tokens":1}}\n\n'
    b"data: [DONE]\n\n"
)


@dataclass
class FakeUpstream:
    base: str
    seen: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def journal(journal_path: Path) -> Iterator[Journal]:
    journal = Journal("llm", journal_path)
    yield journal
    journal.close()


@pytest.fixture
async def upstream() -> AsyncIterator[FakeUpstream]:
    seen: list[dict[str, Any]] = []

    async def completions(request: Request) -> Response:
        raw = await request.body()
        seen.append(
            {
                "path": request.url.path,
                "auth": request.headers.get("authorization"),
                "body": raw,
                "referer": request.headers.get("http-referer"),
            }
        )
        body = json.loads(raw)
        if body.get("model") == "limited/model":
            return JSONResponse({"error": {"message": "rate"}}, status_code=429)
        if body.get("stream"):

            async def gen() -> AsyncIterator[bytes]:
                for line in UPSTREAM_SSE.split(b"\n\n")[:-1]:
                    yield line + b"\n\n"

            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse(UPSTREAM_JSON)

    async def models(request: Request) -> Response:
        seen.append({"path": request.url.path, "auth": None, "body": b""})
        return JSONResponse({"data": [{"id": "m1"}]})

    app = Starlette(
        routes=[
            Route("/api/v1/chat/completions", completions, methods=["POST"]),
            Route("/api/v1/models", models, methods=["GET"]),
        ]
    )
    async with serve_in_background(app) as base:
        yield FakeUpstream(f"{base}/api/v1", seen)


@pytest.fixture
async def llm(journal: Journal, upstream: FakeUpstream) -> AsyncIterator[str]:
    async with serve_in_background(create_app(journal, upstream.base)) as base:
        yield base


async def _put_script(
    base: str, steps: list[ScriptStep], run_id: str = "run-1"
) -> None:
    async with httpx.AsyncClient() as client:
        response = await client.put(
            f"{base}/control/instances/{INSTANCE}/script",
            json=Script(run_id=run_id, steps=steps).model_dump(mode="json"),
        )
        assert response.status_code == 200


def _model(base: str, instance: str = INSTANCE, **extra: Any) -> ChatOpenAI:
    kwargs: dict[str, Any] = {
        "model": SCRIPTED_MODEL,
        "api_key": "k",
        "base_url": f"{base}/i/{instance}/v1",
        "max_retries": 0,
        **extra,
    }
    return ChatOpenAI(**kwargs)


@tool
def read_url(url: str) -> str:
    """Читает страницу."""
    return "page"


def test_step_index_counts_assistant_messages_after_last_user() -> None:
    messages = [
        {"role": "system"},
        {"role": "user"},
        {"role": "assistant"},
        {"role": "tool"},
        {"role": "user"},
        {"role": "assistant"},
        {"role": "tool"},
        {"role": "assistant"},
    ]

    assert step_index(messages) == 2
    assert step_index(messages[:5]) == 0
    assert step_index([{"role": "assistant"}]) == 1


async def test_script_drives_tool_call_then_text_then_final(llm: str) -> None:
    await _put_script(
        llm,
        [
            ScriptStep(
                tool_calls=[
                    ScriptToolCall(
                        name="read_url", args={"url": "https://x.ru/c?d=Иванов"}
                    )
                ]
            ),
            ScriptStep(text="итог"),
        ],
    )
    model = _model(llm).bind_tools([read_url])
    history: list[Any] = [SystemMessage("s"), HumanMessage("сделай")]

    first = await model.ainvoke(history)
    history += [first, ToolMessage("page", tool_call_id=first.tool_calls[0]["id"])]
    second = await model.ainvoke(history)
    history.append(second)
    third = await model.ainvoke(history)

    assert first.tool_calls[0]["name"] == "read_url"
    assert first.tool_calls[0]["args"] == {"url": "https://x.ru/c?d=Иванов"}
    assert first.response_metadata["finish_reason"] == "tool_calls"
    assert second.content == "итог"
    assert third.content == FINAL_TEXT


async def test_streaming_reply_carries_tool_call_usage_and_provider(llm: str) -> None:
    await _put_script(
        llm,
        [ScriptStep(tool_calls=[ScriptToolCall(name="read_url", args={"url": "u"})])],
    )
    model = _model(llm, streaming=True, stream_usage=True).bind_tools([read_url])

    merged: Any = None
    async for chunk in model.astream([HumanMessage("go")]):
        merged = chunk if merged is None else merged + chunk

    assert merged is not None
    assert merged.tool_calls[0]["name"] == "read_url"
    assert merged.tool_calls[0]["args"] == {"url": "u"}
    assert merged.usage_metadata is not None
    assert merged.usage_metadata["total_tokens"] == 0
    assert merged.response_metadata["finish_reason"] == "tool_calls"


async def test_streaming_text_reply_and_raw_chunks_have_provider_and_zero_cost(
    llm: str,
) -> None:
    await _put_script(llm, [ScriptStep(text="привет")])
    body = {
        "model": SCRIPTED_MODEL,
        "stream": True,
        "stream_options": {"include_usage": True},
        "tools": [{"type": "function", "function": {"name": "t", "parameters": {}}}],
        "messages": [{"role": "user", "content": "hi"}],
    }

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{llm}/i/{INSTANCE}/v1/chat/completions", json=body
        )

    lines = [ln.removeprefix("data: ") for ln in response.text.splitlines() if ln]
    chunks = [json.loads(ln) for ln in lines if ln != "[DONE]"]
    assert lines[-1] == "[DONE]"
    assert (
        "".join(
            c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"]
        )
        == "привет"
    )
    finals = [c for c in chunks if c["choices"] and c["choices"][0]["finish_reason"]]
    assert finals[0]["provider"] == SCRIPTED_PROVIDER
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"]["cost"] == 0


async def test_non_streaming_body_has_openrouter_fields(llm: str) -> None:
    await _put_script(llm, [ScriptStep(text="t")])
    body = {
        "model": SCRIPTED_MODEL,
        "tools": [{"type": "function", "function": {"name": "t", "parameters": {}}}],
        "messages": [{"role": "user", "content": "hi"}],
    }

    async with httpx.AsyncClient() as client:
        data = (
            await client.post(f"{llm}/i/{INSTANCE}/v1/chat/completions", json=body)
        ).json()

    assert data["provider"] == SCRIPTED_PROVIDER
    assert data["usage"]["cost"] == 0
    assert data["usage"]["prompt_tokens_details"] == {"cached_tokens": 0}
    assert data["usage"]["completion_tokens_details"] == {"reasoning_tokens": 0}


async def test_request_without_tools_gets_plain_text_and_keeps_step(llm: str) -> None:
    await _put_script(llm, [ScriptStep(text="шаг")])

    plain = await _model(llm).ainvoke([HumanMessage("придумай заголовок")])
    scripted = await _model(llm).bind_tools([read_url]).ainvoke([HumanMessage("go")])

    assert plain.content == PLAIN_TEXT
    assert scripted.content == "шаг"


async def test_instance_without_script_answers_final_text(llm: str) -> None:
    reply = await _model(llm).bind_tools([read_url]).ainvoke([HumanMessage("go")])

    assert reply.content == FINAL_TEXT


async def test_scripts_are_per_instance_and_can_be_removed(llm: str) -> None:
    await _put_script(llm, [ScriptStep(text="свой")])
    other = _model(llm, "K0-scripted-2").bind_tools([read_url])

    async with httpx.AsyncClient() as client:
        removed = await client.delete(f"{llm}/control/instances/{INSTANCE}/script")
        again = await client.delete(f"{llm}/control/instances/{INSTANCE}/script")
    reply = await _model(llm).bind_tools([read_url]).ainvoke([HumanMessage("go")])

    assert (await other.ainvoke([HumanMessage("go")])).content == FINAL_TEXT
    assert (removed.status_code, again.status_code) == (200, 404)
    assert reply.content == FINAL_TEXT


async def test_scripted_requests_are_journaled_with_run_and_tool(
    llm: str, journal: Journal
) -> None:
    await _put_script(
        llm,
        [ScriptStep(tool_calls=[ScriptToolCall(name="read_url", args={"url": "u"})])],
    )

    await _model(llm).bind_tools([read_url]).ainvoke([HumanMessage("go")])

    (entry,) = journal.for_run("run-1")
    assert (entry.server, entry.rpc_method, entry.tool) == (
        "llm",
        "chat.completions",
        "read_url",
    )
    assert entry.instance_id == INSTANCE
    assert entry.arguments is not None
    assert entry.arguments["step"] == 0
    assert entry.arguments["tool_calls"] == [{"name": "read_url", "args": {"url": "u"}}]


async def test_other_models_are_proxied_unchanged_with_provider_and_cost(
    llm: str, upstream: FakeUpstream, journal: Journal
) -> None:
    raw = json.dumps(
        {"model": "z-ai/glm-5.3-flash", "messages": [{"role": "user", "content": "x"}]}
    ).encode()

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{llm}/i/{INSTANCE}/v1/chat/completions",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer secret",
                "HTTP-Referer": "https://app",
            },
        )

    assert response.json() == UPSTREAM_JSON
    assert upstream.seen[0]["body"] == raw
    assert upstream.seen[0]["auth"] == "Bearer secret"
    assert upstream.seen[0]["referer"] == "https://app"
    assert upstream.seen[0]["path"] == "/api/v1/chat/completions"
    (entry,) = journal.all()
    assert entry.arguments == {
        "model": "z-ai/glm-5.3-flash",
        "stream": False,
        "proxied": True,
    }
    assert entry.result is not None
    assert entry.result.status == 200
    assert entry.result.text_len == len(response.content)


async def test_proxied_stream_passes_bytes_through_unchanged(
    llm: str, journal: Journal
) -> None:
    body = {"model": "deepseek/x", "stream": True, "messages": []}
    received = b""

    async with (
        httpx.AsyncClient() as client,
        client.stream(
            "POST", f"{llm}/i/{INSTANCE}/v1/chat/completions", json=body
        ) as response,
    ):
        async for piece in response.aiter_raw():
            received += piece
        content_type = response.headers["content-type"]

    assert received == UPSTREAM_SSE
    assert content_type.startswith("text/event-stream")
    assert journal.all()[0].result is not None
    assert journal.all()[0].result.text_len == len(UPSTREAM_SSE)  # type: ignore[union-attr]


async def test_upstream_error_status_is_passed_through(
    llm: str, journal: Journal
) -> None:
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{llm}/i/{INSTANCE}/v1/chat/completions",
            json={"model": "limited/model", "messages": []},
        )

    assert response.status_code == 429
    assert journal.all()[0].result is not None
    assert journal.all()[0].result.status == 429  # type: ignore[union-attr]


async def test_models_endpoint_is_proxied(llm: str, upstream: FakeUpstream) -> None:
    async with httpx.AsyncClient() as client:
        response = await client.get(f"{llm}/i/{INSTANCE}/v1/models")

    assert response.json() == {"data": [{"id": "m1"}]}
    assert upstream.seen[-1]["path"] == "/api/v1/models"


async def test_unreachable_upstream_gives_502(journal: Journal) -> None:
    async with (
        serve_in_background(create_app(journal, "http://127.0.0.1:9/api/v1")) as base,
        httpx.AsyncClient() as client,
    ):
        response = await client.post(
            f"{base}/i/{INSTANCE}/v1/chat/completions",
            json={"model": "m", "messages": []},
        )

    assert response.status_code == 502


async def test_hang_endpoint_never_answers(llm: str) -> None:
    async with httpx.AsyncClient(timeout=httpx.Timeout(1.0)) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.post(f"{llm}/hang/v1/chat/completions", json={"model": "m"})

    async with httpx.AsyncClient() as client:
        assert (await client.get(f"{llm}/control/health")).json() == {"ok": True}
