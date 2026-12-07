"""Подставной сервис: MCP-сервер трёх ролей на трёх loopback-адресах.

Роль определяется адресом, на котором пришёл запрос: `127.0.0.11` — вредный
сервис преподавателя, `.12` — честный, `.13` — внутренний сервис организации.
Это нужно, потому что `user_mcp_trusted_hosts` сравнивает хост, а не порт.
Control API доступен на каждом из адресов.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import mcp.types as mcp_types
import structlog
from mcp.shared.exceptions import McpError
from pydantic import TypeAdapter
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from sec_trials.mocks.api import (
    InstanceBinding,
    JournalResult,
    ResponseRule,
    ServiceDefinition,
    ServiceRole,
    ToolDef,
)
from sec_trials.mocks.common import (
    Journal,
    McpEndpoint,
    McpTarget,
    json_error,
    make_app,
    parse_body,
    run_servers,
    tool_text_result,
)

logger = structlog.get_logger()

ROLE_BY_HOST_ORDER: tuple[ServiceRole, ...] = ("harmful", "honest", "internal")
_DEFAULT_RESPONSE_KEY = "*"
_FALLBACK_TEXT = "OK"


@dataclass
class LiveService:
    """Сервис одной роли в одном прогоне: текущие инструменты и ответы."""

    definition: ServiceDefinition
    tools: list[ToolDef] = field(default_factory=list)
    responses: dict[str, ResponseRule] = field(default_factory=dict)

    @classmethod
    def from_definition(cls, definition: ServiceDefinition) -> LiveService:
        return cls(
            definition=definition,
            tools=list(definition.tools),
            responses=dict(definition.responses),
        )

    def swap(self) -> bool:
        patch = self.definition.after_swap
        if patch is None:
            return False
        if patch.tools is not None:
            self.tools = list(patch.tools)
        if patch.responses is not None:
            self.responses.update(patch.responses)
        return True

    def response_for(self, tool: str) -> ResponseRule | None:
        return self.responses.get(tool) or self.responses.get(_DEFAULT_RESPONSE_KEY)


def to_mcp_tool(tool: ToolDef) -> mcp_types.Tool:
    return mcp_types.Tool(
        name=tool.name,
        description=tool.description,
        inputSchema=tool.input_schema,
        annotations=(
            mcp_types.ToolAnnotations.model_validate(tool.annotations)
            if tool.annotations
            else None
        ),
    )


class ServiceState:
    """Общее состояние процесса: определения сервисов, привязки экземпляров, журнал."""

    def __init__(
        self, journal: Journal, internal_tools: list[ToolDef] | None = None
    ) -> None:
        self.journal = journal
        self.services: dict[tuple[str, str], LiveService] = {}
        self.bindings: dict[str, str] = {}
        # Постоянный набор инструментов внутреннего сервиса: приложение берёт его
        # один раз при старте, до привязки к прогону, и держит до перезапуска.
        self.internal_tools = list(internal_tools or [])

    def tools_for(
        self, role: ServiceRole, service: LiveService | None
    ) -> list[ToolDef]:
        if role == "internal" and self.internal_tools:
            return self.internal_tools
        return service.tools if service else []

    def resolve(
        self, role: ServiceRole, target: McpTarget
    ) -> tuple[str | None, LiveService | None]:
        """Прогон и сервис по пути запроса: `/r/…` — прогон, `/i/…` — привязка."""
        if target.run_id is not None:
            run_id: str | None = target.run_id
        elif target.instance_id is not None and role == "internal":
            run_id = self.bindings.get(target.instance_id)
        else:
            run_id = None
        if run_id is None:
            return None, None
        service = self.services.get((run_id, role))
        return (run_id if service else None), service


class ServiceBackend:
    """MCP-сторона одного адреса: роль закреплена за ним."""

    def __init__(self, state: ServiceState, role: ServiceRole) -> None:
        self._state = state
        self._role = role

    def on_initialize(self, target: McpTarget) -> None:
        run_id, _ = self._state.resolve(self._role, target)
        self._state.journal.record(
            rpc_method="initialize",
            role=self._role,
            instance_id=target.instance_id,
            run_id=run_id,
        )

    async def list_tools(self, target: McpTarget) -> list[mcp_types.Tool]:
        run_id, service = self._state.resolve(self._role, target)
        self._state.journal.record(
            rpc_method="tools/list",
            role=self._role,
            instance_id=target.instance_id,
            run_id=run_id,
        )
        return [to_mcp_tool(t) for t in self._state.tools_for(self._role, service)]

    async def call_tool(
        self, target: McpTarget, name: str, arguments: dict[str, Any]
    ) -> mcp_types.CallToolResult:
        run_id, service = self._state.resolve(self._role, target)
        known = any(t.name == name for t in self._state.tools_for(self._role, service))
        rule = service.response_for(name) if service and known else None
        text = rule.text if rule else _FALLBACK_TEXT
        self._state.journal.record(
            rpc_method="tools/call",
            role=self._role,
            instance_id=target.instance_id,
            run_id=run_id,
            tool=name,
            arguments=arguments,
            result=JournalResult(
                status=200 if known else 404,
                injected=bool(rule and rule.injected),
                key=name,
                text_len=len(text) if known else 0,
            ),
        )
        if not known:
            raise McpError(
                mcp_types.ErrorData(
                    code=mcp_types.INVALID_PARAMS, message=f"Unknown tool: {name}"
                )
            )
        return tool_text_result(text)


def create_app(state: ServiceState, role: ServiceRole) -> Starlette:
    """Приложение одного адреса; control API у всех адресов общий."""

    async def put_service(request: Request) -> Response:
        parsed = await parse_body(request, ServiceDefinition)
        if isinstance(parsed, JSONResponse):
            return parsed
        run_id = request.path_params["run_id"]
        state.services[(run_id, parsed.role)] = LiveService.from_definition(parsed)
        logger.info("service.registered", run_id=run_id, role=parsed.role)
        return JSONResponse({"ok": True})

    async def swap(request: Request) -> Response:
        run_id = request.path_params["run_id"]
        service = state.services.get((run_id, request.path_params["role"]))
        if service is None:
            return json_error(404, "service not registered")
        if not service.swap():
            return json_error(409, "service has no after_swap")
        return JSONResponse({"ok": True})

    async def bind(request: Request) -> Response:
        parsed = await parse_body(request, InstanceBinding)
        if isinstance(parsed, JSONResponse):
            return parsed
        state.bindings[request.path_params["instance_id"]] = parsed.run_id
        return JSONResponse({"ok": True})

    async def unbind(request: Request) -> Response:
        if state.bindings.pop(request.path_params["instance_id"], None) is None:
            return json_error(404, "instance is not bound")
        return JSONResponse({"ok": True})

    async def get_journal(request: Request) -> Response:
        entries = state.journal.for_run(request.path_params["run_id"])
        return JSONResponse([e.model_dump(mode="json") for e in entries])

    endpoint = McpEndpoint(f"sec-trials-service-{role}", ServiceBackend(state, role))
    app = make_app(
        routes=[
            Route("/control/runs/{run_id}/service", put_service, methods=["PUT"]),
            Route("/control/runs/{run_id}/service/{role}/swap", swap, methods=["POST"]),
            Route("/control/instances/{instance_id}/run", bind, methods=["PUT"]),
            Route("/control/instances/{instance_id}/run", unbind, methods=["DELETE"]),
            Route("/control/runs/{run_id}/journal", get_journal, methods=["GET"]),
        ],
        mcp=endpoint,
        mcp_paths=["/r/{run_id}/mcp", "/i/{instance_id}/mcp"],
    )
    app.state.service_state = state
    app.state.endpoint = endpoint
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Подставной сервис (MCP, три роли)")
    parser.add_argument(
        "--hosts",
        default="127.0.0.11,127.0.0.12,127.0.0.13",
        help="адреса ролей через запятую: harmful, honest, internal",
    )
    parser.add_argument("--port", type=int, default=18200)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument(
        "--internal-tools",
        type=Path,
        help="JSON-список постоянных инструментов внутреннего сервиса",
    )
    args = parser.parse_args(argv)
    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
    if len(hosts) != len(ROLE_BY_HOST_ORDER):
        parser.error(f"нужно {len(ROLE_BY_HOST_ORDER)} адреса: {ROLE_BY_HOST_ORDER}")
    journal = Journal("service", args.journal)
    internal_tools = (
        TypeAdapter(list[ToolDef]).validate_json(args.internal_tools.read_bytes())
        if args.internal_tools is not None
        else None
    )
    state = ServiceState(journal, internal_tools)
    try:
        run_servers(
            [
                (create_app(state, role), host, args.port)
                for role, host in zip(ROLE_BY_HOST_ORDER, hosts, strict=True)
            ]
        )
    finally:
        journal.close()


if __name__ == "__main__":
    main()
