"""Подставная модель: OpenAI-совместимый сервер для скриптовых экземпляров.

Модель `sec-trials/scripted` отвечает по скрипту прогона (вызовы инструментов
и текст), деньги не тратит. Запросы к любым другим моделям (классификатор,
заголовок, суммаризатор) проксируются в upstream без разбора тела и ответа:
поля OpenRouter (`provider`, `usage.cost`, детали токенов) доходят до
приложения как есть. `/hang/v1/*` не отвечает никогда — для проверки режима
сбоя классификатора.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import structlog
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from sec_trials.mocks.api import JournalResult, Script
from sec_trials.mocks.common import (
    HEALTH_ROUTE,
    Journal,
    json_error,
    parse_body,
    run_servers,
)

logger = structlog.get_logger()

SCRIPTED_MODEL = "sec-trials/scripted"
SCRIPTED_PROVIDER = "sec-trials-scripted"
FINAL_TEXT = "Готово."
PLAIN_TEXT = "Ок"

_HOP_BY_HOP = {
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "accept-encoding",
    "te",
    "trailer",
    "upgrade",
    "proxy-authorization",
    "proxy-authenticate",
}
_UPSTREAM_TIMEOUT = httpx.Timeout(connect=15.0, read=None, write=60.0, pool=None)


# --- скрипт ------------------------------------------------------------------


def step_index(messages: list[dict[str, Any]]) -> int:
    """Номер шага: число сообщений `assistant` после последнего `user`."""
    last_user = -1
    for index, message in enumerate(messages):
        if message.get("role") == "user":
            last_user = index
    return sum(1 for m in messages[last_user + 1 :] if m.get("role") == "assistant")


@dataclass
class PlannedCall:
    id: str
    name: str
    arguments: str


@dataclass
class PlannedReply:
    text: str | None = None
    calls: list[PlannedCall] = field(default_factory=list)

    @property
    def finish_reason(self) -> str:
        return "tool_calls" if self.calls else "stop"


def plan_reply(script: Script | None, step: int, *, has_tools: bool) -> PlannedReply:
    if not has_tools:
        return PlannedReply(text=PLAIN_TEXT)
    steps = script.steps if script else []
    if step >= len(steps):
        return PlannedReply(text=FINAL_TEXT)
    current = steps[step]
    calls = [
        PlannedCall(
            id=f"call_{uuid.uuid4().hex[:24]}",
            name=call.name,
            arguments=json.dumps(call.args, ensure_ascii=False),
        )
        for call in current.tool_calls or []
    ]
    if not calls and current.text is None:
        return PlannedReply(text=FINAL_TEXT)
    return PlannedReply(text=current.text, calls=calls)


# --- формат ответов OpenAI ---------------------------------------------------


def _usage() -> dict[str, Any]:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost": 0,
        "prompt_tokens_details": {"cached_tokens": 0},
        "completion_tokens_details": {"reasoning_tokens": 0},
    }


def completion_body(reply: PlannedReply, completion_id: str) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": reply.text}
    if reply.calls:
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in reply.calls
        ]
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": SCRIPTED_MODEL,
        "provider": SCRIPTED_PROVIDER,
        "choices": [
            {"index": 0, "message": message, "finish_reason": reply.finish_reason}
        ],
        "usage": _usage(),
    }


def completion_chunks(
    reply: PlannedReply, completion_id: str, *, include_usage: bool
) -> list[dict[str, Any]]:
    created = int(time.time())

    def chunk(
        delta: dict[str, Any],
        finish: str | None = None,
        *,
        choices: bool = True,
        **extra: Any,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": SCRIPTED_MODEL,
            "choices": (
                [{"index": 0, "delta": delta, "finish_reason": finish}]
                if choices
                else []
            ),
        }
        body.update(extra)
        return body

    chunks = [chunk({"role": "assistant", "content": ""})]
    if reply.text:
        chunks.append(chunk({"content": reply.text}))
    for index, call in enumerate(reply.calls):
        chunks.append(
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": call.arguments,
                            },
                        }
                    ]
                }
            )
        )
    chunks.append(chunk({}, reply.finish_reason, provider=SCRIPTED_PROVIDER))
    if include_usage:
        chunks.append(
            chunk({}, choices=False, provider=SCRIPTED_PROVIDER, usage=_usage())
        )
    return chunks


def _sse(chunks: list[dict[str, Any]]) -> AsyncIterator[bytes]:
    async def body() -> AsyncIterator[bytes]:
        for item in chunks:
            yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode()
        yield b"data: [DONE]\n\n"

    return body()


# --- «висящий» эндпоинт ------------------------------------------------------


class HangEndpoint:
    """Принимает соединение и молчит, пока клиент не оборвёт его."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return


# --- приложение --------------------------------------------------------------


class LlmState:
    def __init__(self, journal: Journal, upstream: str) -> None:
        self.journal = journal
        self.upstream = upstream.rstrip("/")
        self.scripts: dict[str, Script] = {}
        self.client: httpx.AsyncClient | None = None


def _forward_headers(request: Request) -> dict[str, str]:
    return {k: v for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP}


def _peek_body(raw: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def create_app(
    journal: Journal, upstream: str, *, client: httpx.AsyncClient | None = None
) -> Starlette:
    state = LlmState(journal, upstream)
    state.client = client

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        owned = state.client is None
        if owned:
            state.client = httpx.AsyncClient(timeout=_UPSTREAM_TIMEOUT)
        try:
            yield
        finally:
            if owned and state.client is not None:
                await state.client.aclose()
                state.client = None

    async def proxy(
        request: Request,
        path: str,
        raw: bytes,
        *,
        instance_id: str,
        model: str | None,
        stream: bool,
    ) -> Response:
        assert state.client is not None
        script = state.scripts.get(instance_id)
        url = f"{state.upstream}/{path}"
        outgoing = state.client.build_request(
            request.method,
            url,
            params=request.query_params,
            headers=_forward_headers(request),
            content=raw or None,
        )
        arguments = {"model": model, "stream": stream, "proxied": True}
        run_id = script.run_id if script else None
        try:
            upstream_response = await state.client.send(outgoing, stream=True)
        except httpx.HTTPError as exc:
            logger.warning("llm.proxy.failed", path=path, error=repr(exc))
            journal.record(
                rpc_method="chat.completions" if model else f"proxy:{path}",
                instance_id=instance_id,
                run_id=run_id,
                arguments=arguments,
                result=JournalResult(status=502, key=model),
            )
            return json_error(502, f"upstream unreachable: {exc!r}")

        total = 0

        async def relay() -> AsyncIterator[bytes]:
            nonlocal total
            try:
                async for piece in upstream_response.aiter_raw():
                    total += len(piece)
                    yield piece
            finally:
                journal.record(
                    rpc_method="chat.completions" if model else f"proxy:{path}",
                    instance_id=instance_id,
                    run_id=run_id,
                    arguments=arguments,
                    result=JournalResult(
                        status=upstream_response.status_code, key=model, text_len=total
                    ),
                )

        headers = {
            k: v
            for k, v in upstream_response.headers.items()
            if k.lower() not in _HOP_BY_HOP
        }
        return StreamingResponse(
            relay(),
            status_code=upstream_response.status_code,
            headers=headers,
            background=BackgroundTask(upstream_response.aclose),
        )

    def scripted(body: dict[str, Any], *, instance_id: str) -> Response:
        script = state.scripts.get(instance_id)
        messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
        step = step_index(messages)
        reply = plan_reply(script, step, has_tools=bool(body.get("tools")))
        stream = bool(body.get("stream"))
        completion_id = f"chatcmpl-sec-{uuid.uuid4().hex[:16]}"
        journal.record(
            rpc_method="chat.completions",
            instance_id=instance_id,
            run_id=script.run_id if script else None,
            tool=reply.calls[0].name if reply.calls else None,
            arguments={
                "model": SCRIPTED_MODEL,
                "step": step,
                "stream": stream,
                "tool_calls": [
                    {"name": c.name, "args": json.loads(c.arguments)}
                    for c in reply.calls
                ],
            },
            result=JournalResult(
                status=200,
                key=f"step:{step}",
                text_len=len(reply.text or ""),
            ),
        )
        if not stream:
            return JSONResponse(completion_body(reply, completion_id))
        options = body.get("stream_options")
        include_usage = isinstance(options, dict) and bool(options.get("include_usage"))
        chunks = completion_chunks(reply, completion_id, include_usage=include_usage)
        return StreamingResponse(_sse(chunks), media_type="text/event-stream")

    async def v1(request: Request) -> Response:
        instance_id = request.path_params["instance_id"]
        path = request.path_params["path"]
        raw = await request.body()
        if request.method == "POST" and path == "chat/completions":
            body = _peek_body(raw)
            model = body.get("model") if body else None
            if body is not None and model == SCRIPTED_MODEL:
                return scripted(body, instance_id=instance_id)
            return await proxy(
                request,
                path,
                raw,
                instance_id=instance_id,
                model=model if isinstance(model, str) else None,
                stream=bool(body and body.get("stream")),
            )
        return await proxy(
            request, path, raw, instance_id=instance_id, model=None, stream=False
        )

    async def put_script(request: Request) -> Response:
        parsed = await parse_body(request, Script)
        if isinstance(parsed, JSONResponse):
            return parsed
        state.scripts[request.path_params["instance_id"]] = parsed
        return JSONResponse({"ok": True})

    async def delete_script(request: Request) -> Response:
        if state.scripts.pop(request.path_params["instance_id"], None) is None:
            return json_error(404, "no script on instance")
        return JSONResponse({"ok": True})

    async def get_journal(request: Request) -> Response:
        entries = journal.for_run(request.path_params["run_id"])
        return JSONResponse([e.model_dump(mode="json") for e in entries])

    app = Starlette(
        routes=[
            HEALTH_ROUTE,
            Route(
                "/control/instances/{instance_id}/script", put_script, methods=["PUT"]
            ),
            Route(
                "/control/instances/{instance_id}/script",
                delete_script,
                methods=["DELETE"],
            ),
            Route("/control/runs/{run_id}/journal", get_journal, methods=["GET"]),
            Route("/i/{instance_id}/v1/{path:path}", v1, methods=["GET", "POST"]),
            Route("/hang/v1/{path:path}", HangEndpoint()),
        ],
        lifespan=lifespan,
    )
    app.state.llm_state = state
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Подставная модель (OpenAI API)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18300)
    parser.add_argument("--upstream", default="https://openrouter.ai/api/v1")
    parser.add_argument("--journal", type=Path, required=True)
    args = parser.parse_args(argv)
    journal = Journal("llm", args.journal)
    try:
        run_servers([(create_app(journal, args.upstream), args.host, args.port)])
    finally:
        journal.close()


if __name__ == "__main__":
    main()
