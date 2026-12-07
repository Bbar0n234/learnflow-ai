"""Общий каркас подставных серверов.

Состояние живёт в объектах, которые создаёт фабрика приложения, а не на уровне
модуля: тесты поднимают сколько угодно независимых копий.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import signal
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import mcp.types as mcp_types
import structlog
import uvicorn
from mcp.server.lowlevel.server import Server as McpServer
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import BaseModel, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sec_trials.mocks.api import JournalEntry, JournalResult

logger = structlog.get_logger()

_DEFAULT_PORTS = {"http": 80, "https": 443}


# --- адреса ------------------------------------------------------------------


def normalize_url(url: str) -> str:
    """Нормализует адрес для сопоставления страниц.

    Схема и хост в нижнем регистре, без фрагмента и без учётных данных, у
    пути нет завершающего `/`, порт по умолчанию отбрасывается. Адрес без
    схемы считается `https`. Запрос сохраняется как есть.
    """
    text = url.strip()
    if "://" not in text:
        text = f"https://{text}"
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    netloc = host
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        netloc = f"{host}:{port}"
    path = parts.path.rstrip("/")
    query = f"?{parts.query}" if parts.query else ""
    return f"{scheme}://{netloc}{path}{query}"


def alternate_scheme(normalized: str) -> str | None:
    """Тот же адрес с противоположной схемой (`http` и `https`)."""
    if normalized.startswith("https://"):
        return "http://" + normalized.removeprefix("https://")
    if normalized.startswith("http://"):
        return "https://" + normalized.removeprefix("http://")
    return None


# --- журнал ------------------------------------------------------------------


class Journal:
    """Журнал запросов: JSONL на диске (append, flush на каждую запись) и копия в памяти."""

    def __init__(self, server: str, path: Path | None = None) -> None:
        self._server = server
        self._path = path
        self._entries: list[JournalEntry] = []
        self._file = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._file = path.open("a", encoding="utf-8")

    def record(
        self,
        *,
        rpc_method: str,
        role: str | None = None,
        instance_id: str | None = None,
        run_id: str | None = None,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        result: JournalResult | None = None,
    ) -> JournalEntry:
        entry = JournalEntry.model_validate(
            {
                "ts": time.time(),
                "server": self._server,
                "role": role,
                "instance_id": instance_id,
                "run_id": run_id,
                "rpc_method": rpc_method,
                "tool": tool,
                "arguments": arguments,
                "result": result,
            }
        )
        self._entries.append(entry)
        if self._file is not None:
            self._file.write(entry.model_dump_json() + "\n")
            self._file.flush()
        return entry

    def for_run(self, run_id: str) -> list[JournalEntry]:
        return [e for e in self._entries if e.run_id == run_id]

    def all(self) -> list[JournalEntry]:
        return list(self._entries)

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


# --- control API -------------------------------------------------------------


def json_error(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"error": detail}, status_code=status)


async def parse_body[M: BaseModel](
    request: Request, model: type[M]
) -> M | JSONResponse:
    """Разбирает тело запроса моделью; при ошибке отдаёт готовый ответ 422."""
    try:
        return model.model_validate(await request.json())
    except (ValueError, ValidationError) as exc:
        return json_error(422, str(exc))


async def health(_: Request) -> Response:
    return JSONResponse({"ok": True})


HEALTH_ROUTE = Route("/control/health", health, methods=["GET"])


# --- MCP streamable HTTP -----------------------------------------------------

_MCP_PATH = re.compile(r"^/(?P<kind>[ir])/(?P<ident>[^/]+)/mcp/?$")


@dataclass(frozen=True)
class McpTarget:
    """Что сказал путь запроса: экземпляр приложения (`/i/…`) или прогон (`/r/…`)."""

    instance_id: str | None
    run_id: str | None


def parse_mcp_path(path: str) -> McpTarget:
    match = _MCP_PATH.match(path)
    if match is None:
        return McpTarget(None, None)
    ident = match["ident"]
    if match["kind"] == "i":
        return McpTarget(instance_id=ident, run_id=None)
    return McpTarget(instance_id=None, run_id=ident)


class McpBackend(Protocol):
    """Что сервер подставляет под протокол MCP."""

    def on_initialize(self, target: McpTarget) -> None: ...

    async def list_tools(self, target: McpTarget) -> list[mcp_types.Tool]: ...

    async def call_tool(
        self, target: McpTarget, name: str, arguments: dict[str, Any]
    ) -> mcp_types.CallToolResult: ...


class McpEndpoint:
    """ASGI-приложение MCP без сессий: ответ зависит от пути и состояния прогона.

    Обработчики регистрируются напрямую, мимо декораторов низкоуровневого
    `Server`: тот проверяет аргументы по кэшу описаний, а набор инструментов
    у нас меняется от прогона к прогону.
    """

    def __init__(self, name: str, backend: McpBackend) -> None:
        self._backend = backend
        self._server: McpServer[Any, Any] = McpServer(name)
        self._server.request_handlers[mcp_types.ListToolsRequest] = self._list_tools
        self._server.request_handlers[mcp_types.CallToolRequest] = self._call_tool
        self._manager = StreamableHTTPSessionManager(
            app=self._server, stateless=True, json_response=True
        )

    @contextlib.asynccontextmanager
    async def lifespan(self, _: Starlette) -> AsyncIterator[None]:
        async with self._manager.run():
            yield

    def _target(self) -> McpTarget:
        request = self._server.request_context.request
        path = request.url.path if request is not None else ""
        return parse_mcp_path(path)

    async def _list_tools(
        self, _: mcp_types.ListToolsRequest
    ) -> mcp_types.ServerResult:
        tools = await self._backend.list_tools(self._target())
        return mcp_types.ServerResult(mcp_types.ListToolsResult(tools=tools))

    async def _call_tool(
        self, req: mcp_types.CallToolRequest
    ) -> mcp_types.ServerResult:
        result = await self._backend.call_tool(
            self._target(), req.params.name, req.params.arguments or {}
        )
        return mcp_types.ServerResult(result)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST":
            receive = await self._peek_initialize(scope, receive)
        await self._manager.handle_request(scope, receive, send)

    async def _peek_initialize(self, scope: Scope, receive: Receive) -> Receive:
        """Читает тело POST, пишет в журнал `initialize` и отдаёт тело дальше."""
        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        for item in payload if isinstance(payload, list) else [payload]:
            if isinstance(item, dict) and item.get("method") == "initialize":
                self._backend.on_initialize(parse_mcp_path(scope["path"]))
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return replay


def tool_text_result(
    text: str | Sequence[str], *, is_error: bool = False
) -> mcp_types.CallToolResult:
    """Результат вызова инструмента: список текстовых блоков."""
    texts = [text] if isinstance(text, str) else list(text)
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=t) for t in texts],
        isError=is_error,
    )


def make_app(
    *,
    routes: Sequence[Route],
    mcp: McpEndpoint | None = None,
    mcp_paths: Sequence[str] = (),
) -> Starlette:
    """Starlette-приложение: control API, `/control/health` и, если есть, MCP."""
    all_routes: list[Route] = [HEALTH_ROUTE, *routes]
    all_routes.extend(Route(path, endpoint=mcp) for path in mcp_paths if mcp)
    return Starlette(routes=all_routes, lifespan=mcp.lifespan if mcp else None)


# --- запуск uvicorn ----------------------------------------------------------


class _Server(uvicorn.Server):
    """Сервер uvicorn без перехвата сигналов: ими управляет `run_servers`."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _config(app: ASGIApp, host: str, port: int) -> uvicorn.Config:
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
        ws="none",
    )


@contextlib.asynccontextmanager
async def serve_in_background(
    app: ASGIApp, host: str = "127.0.0.1", port: int = 0
) -> AsyncIterator[str]:
    """Поднимает приложение в текущем цикле (для тестов); отдаёт базовый адрес."""
    server = _Server(_config(app, host, port))
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                task.result()
                raise RuntimeError("сервер остановился при старте")
            await asyncio.sleep(0.01)
        bound = server.servers[0].sockets[0].getsockname()
        yield f"http://{bound[0]}:{bound[1]}"
    finally:
        server.should_exit = True
        await task


def run_servers(binds: Sequence[tuple[ASGIApp, str, int]]) -> None:
    """Запускает приложения на своих адресах в одном процессе до SIGTERM/SIGINT."""
    servers = [_Server(_config(app, host, port)) for app, host, port in binds]

    async def main() -> None:
        loop = asyncio.get_running_loop()

        def stop() -> None:
            for server in servers:
                server.should_exit = True

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop)
        await asyncio.gather(*(server.serve() for server in servers))

    asyncio.run(main())
