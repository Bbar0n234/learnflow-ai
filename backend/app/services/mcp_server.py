"""Service facade for MCP server mutations with full metadata validation.

Security invariants enforced here for every CRUD entry-point:
remote ``tools/list`` fetch → ``SecurityGuard.check(Checkpoint.MCP_METADATA)``
against the full blob → SSRF validation → API-key encryption → persistence.
The guard always exists: with the classifier off, deterministic signals still
decide. Unreachable hosts are fail-closed (HTTP 503). Update paths revalidate
only when mutable surface (``url`` / ``transport`` / ``allowed_tools`` /
``name`` / reactivate) changes. Re-enabling an inherited server that is
switched off in the current scope runs the same fetch-and-check flow
(``recheck_on_enable``).
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

import structlog
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import SSEConnection, StreamableHttpConnection

from app.agent.security.guard import SecurityGuard
from app.agent.security.types import Checkpoint, Decision, McpToolRef, SignalContext
from app.api.schemas.mcp_servers import MCPServerCreate, MCPServerUpdate
from app.infra.mcp import tool_definition
from app.repositories.mcp_server import MCPServerRepository
from app.services.encryption import EncryptionService
from app.services.exceptions import (
    SecurityPolicyViolationError,
    UpstreamUnavailableError,
)
from app.services.url_validator import mcp_no_redirect_client_factory, validate_url

logger = structlog.get_logger()

Scope = Literal["user", "project", "thread"]

_TEXT_SCHEMA_KEYS = frozenset({"description", "title", "examples", "default", "enum"})


def _build_test_connection(
    url: str, transport: str, api_key: str | None, timeout: int
) -> SSEConnection | StreamableHttpConnection:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    if transport == "sse":
        conn_sse = SSEConnection(
            transport="sse",
            url=url,
            sse_read_timeout=float(timeout),
            httpx_client_factory=mcp_no_redirect_client_factory,
        )
        if headers:
            conn_sse["headers"] = headers
        return conn_sse
    # StreamableHttpConnection.timeout expects timedelta; passing int is accepted
    # at runtime but mismatches the TypedDict annotation.
    conn_http = StreamableHttpConnection(
        transport="streamable_http",
        url=url,
        timeout=timeout,  # type: ignore[typeddict-item]
        httpx_client_factory=mcp_no_redirect_client_factory,
    )
    if headers:
        conn_http["headers"] = headers
    return conn_http


async def fetch_remote_metadata(
    url: str, transport: str, api_key: str | None, timeout: int = 30
) -> list[dict[str, Any]]:
    """Fetch ``tools/list`` from a remote MCP server.

    Returns a list of ``{name, description, inputSchema, annotations}`` dicts. Raises on
    connectivity / protocol errors — callers map to 503.
    """
    conn = _build_test_connection(url, transport, api_key, timeout)
    client = MultiServerMCPClient({"_validate": conn})
    tools = await client.get_tools(server_name="_validate")

    return [tool_definition(tool) for tool in tools]


def extract_schema_text(schema: Any) -> str:
    """Recursively collect text-valued fields from a JSON Schema.

    Signal/noise balance: the attack surface we care about is *natural
    language* in schema descriptions and examples, not type constraints.
    Types / ``required`` / numeric bounds are skipped.
    """
    parts: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _TEXT_SCHEMA_KEYS:
                    if isinstance(value, str):
                        parts.append(value)
                    elif isinstance(value, list):
                        for item in value:
                            if isinstance(item, str):
                                parts.append(item)
                            elif isinstance(item, dict):
                                _walk(item)
                    elif isinstance(value, dict):
                        _walk(value)
                elif isinstance(value, (dict, list)):
                    _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(schema or {})
    return "\n".join(p.strip() for p in parts if p and p.strip())


def serialize_mcp_meta_blob(
    *,
    name: str,
    transport: str,
    url: str,
    allowed_tools: list[str],
    remote_tools: list[dict[str, Any]],
) -> str:
    """Deterministic serialization of MCP metadata for guard inspection."""
    sections: list[str] = [
        f"name: {name}",
        f"transport: {transport}",
        f"url: {url}",
        f"allowed_tools: {', '.join(allowed_tools or [])}",
    ]
    for tool in remote_tools:
        schema_text = extract_schema_text(tool.get("inputSchema"))
        sections.append(
            "\n".join(
                filter(
                    None,
                    [
                        f"tool.name: {tool.get('name', '')}",
                        f"tool.description: {tool.get('description', '')}",
                        f"tool.schema_text:\n{schema_text}" if schema_text else "",
                    ],
                )
            )
        )
    return "\n---\n".join(sections)


class McpServerService:
    def __init__(
        self,
        repo: MCPServerRepository,
        guard: SecurityGuard,
        encryption: EncryptionService,
        mcp_timeout: int = 30,
        allow_private_urls: bool = False,
    ) -> None:
        self._repo = repo
        self._guard = guard
        self._encryption = encryption
        self._mcp_timeout = mcp_timeout
        self._allow_private_urls = allow_private_urls

    async def guard_and_persist(
        self,
        *,
        scope: Scope,
        owner_id: uuid.UUID,
        payload: MCPServerCreate,
    ) -> Any:
        """Fetch remote tools, run guard on the full blob, persist."""
        plaintext_api_key = getattr(payload, "api_key", None)
        url_str = str(payload.url)

        await self._fetch_and_guard(
            scope=scope,
            owner_id=owner_id,
            server_id=None,
            name=payload.name,
            transport=payload.transport,
            url=url_str,
            allowed_tools=payload.allowed_tools or [],
            api_key=plaintext_api_key,
        )

        data = self._validate_and_encrypt(payload)

        if scope == "user":
            data["user_id"] = owner_id
            return await self._repo.create_user_server(**data)
        if scope == "project":
            data["project_id"] = owner_id
            return await self._repo.create_project_server(**data)
        data["thread_id"] = owner_id
        return await self._repo.create_thread_server(**data)

    async def update_and_reguard(
        self,
        *,
        scope: Scope,
        owner_id: uuid.UUID,
        server: Any,
        payload: MCPServerUpdate,
    ) -> Any:
        """Apply a PUT, revalidating only when mutable surface changes.

        Revalidation rules:
        - ``url`` / ``transport`` / ``allowed_tools`` / ``name`` changed → full flow.
        - Reactivation (``is_active`` false → true) → full flow.
        - ``api_key`` only / deactivation → skip revalidation.
        """
        data = self._apply_update_fields(server, payload)

        if self._needs_revalidation(server, payload):
            await self._fetch_and_guard(
                scope=scope,
                owner_id=owner_id,
                server_id=server.id,
                name=payload.name if payload.name is not None else server.name,
                transport=(
                    payload.transport
                    if payload.transport is not None
                    else server.transport
                ),
                url=str(payload.url) if payload.url is not None else server.url,
                allowed_tools=(
                    payload.allowed_tools
                    if payload.allowed_tools is not None
                    else (server.allowed_tools or [])
                ),
                api_key=getattr(payload, "api_key", None)
                or self._stored_api_key(server),
            )

        if data:
            server = await self._repo.update(server, **data)
        return server

    async def recheck_on_enable(
        self,
        *,
        scope: Scope,
        owner_id: uuid.UUID,
        server: Any,
    ) -> None:
        """Fetch and check a stored server before it is switched back on."""
        await self._fetch_and_guard(
            scope=scope,
            owner_id=owner_id,
            server_id=server.id,
            name=server.name,
            transport=server.transport,
            url=server.url,
            allowed_tools=server.allowed_tools or [],
            api_key=self._stored_api_key(server),
        )

    # -------------------------------------------------------------- helpers

    def _stored_api_key(self, server: Any) -> str | None:
        if server.api_key_encrypted and self._encryption.is_available:
            return self._encryption.decrypt(server.api_key_encrypted)
        return None

    async def _fetch_and_guard(
        self,
        *,
        scope: Scope,
        owner_id: uuid.UUID,
        server_id: uuid.UUID | None,
        name: str,
        transport: str,
        url: str,
        allowed_tools: list[str],
        api_key: str | None,
    ) -> None:
        remote_tools = await self._fetch_or_503(
            url=url, transport=transport, api_key=api_key
        )
        await self._guard_blob(
            scope=scope,
            owner_id=owner_id,
            server_id=server_id,
            name=name,
            transport=transport,
            url=url,
            allowed_tools=allowed_tools,
            remote_tools=remote_tools,
        )

    async def _fetch_or_503(
        self, *, url: str, transport: str, api_key: str | None
    ) -> list[dict[str, Any]]:
        # validate_url raises InvalidURLError (400) or SecurityPolicyViolationError (422)
        validate_url(url, allow_private=self._allow_private_urls)
        try:
            return await fetch_remote_metadata(
                url, transport, api_key, self._mcp_timeout
            )
        except Exception as exc:
            logger.warning("mcp remote metadata fetch failed", url=url, exc_info=True)
            raise UpstreamUnavailableError(
                code="mcp-unreachable",
                status=503,
                detail="MCP-сервер недоступен",
            ) from exc

    async def _guard_blob(
        self,
        *,
        scope: Scope,
        owner_id: uuid.UUID,
        server_id: uuid.UUID | None,
        name: str,
        transport: str,
        url: str,
        allowed_tools: list[str],
        remote_tools: list[dict[str, Any]],
    ) -> None:
        blob = serialize_mcp_meta_blob(
            name=name,
            transport=transport,
            url=url,
            allowed_tools=allowed_tools,
            remote_tools=remote_tools,
        )
        result = await self._guard.check(
            blob,
            Checkpoint.MCP_METADATA,
            trace_ctx={
                "top_level": True,
                "user_id": str(owner_id),
                "scope": f"mcp.{scope}",
            },
            signal_context=SignalContext(
                mcp_tool=McpToolRef(
                    server_id=str(server_id) if server_id is not None else None,
                    server=name,
                )
            ),
        )
        if result.decision == Decision.BLOCK:
            logger.warning(
                "mcp server metadata rejected",
                checkpoint=Checkpoint.MCP_METADATA.value,
                decision=result.decision.value,
                user_id=str(owner_id),
                scope=scope,
                decided_by=result.decided_by,
            )
            raise SecurityPolicyViolationError(reason=result.decided_by)

    @staticmethod
    def _needs_revalidation(server: Any, payload: MCPServerUpdate) -> bool:
        if payload.name is not None and payload.name != server.name:
            return True
        if payload.transport is not None and payload.transport != server.transport:
            return True
        if payload.url is not None and str(payload.url) != server.url:
            return True
        if payload.allowed_tools is not None and payload.allowed_tools != (
            server.allowed_tools or []
        ):
            return True
        return payload.is_active is True and getattr(server, "is_active", True) is False

    def _apply_update_fields(
        self, server: Any, payload: MCPServerUpdate
    ) -> dict[str, Any]:
        data: dict[str, Any] = {}

        if payload.url is not None:
            url_str = str(payload.url)
            # validate_url raises InvalidURLError (400) or SecurityPolicyViolationError (422) directly
            validate_url(url_str, allow_private=self._allow_private_urls)
            data["url"] = url_str
        if payload.name is not None:
            data["name"] = payload.name
        if payload.transport is not None:
            data["transport"] = payload.transport
        if payload.allowed_tools is not None:
            data["allowed_tools"] = payload.allowed_tools
        if payload.is_active is not None:
            data["is_active"] = payload.is_active

        api_key = getattr(payload, "api_key", None)
        if api_key is not None:
            if api_key == "":
                data["api_key_encrypted"] = None
                data["api_key_hint"] = None
            else:
                if not self._encryption.is_available:
                    raise UpstreamUnavailableError(
                        code="encryption-not-configured",
                        status=503,
                        detail="Хранилище API-ключей недоступно: шифрование не настроено",
                    )
                data["api_key_encrypted"] = self._encryption.encrypt(api_key)
                data["api_key_hint"] = (
                    f"{api_key[:4]}...{api_key[-4:]}" if len(api_key) > 8 else "***"
                )
        return data

    def _validate_and_encrypt(self, body: MCPServerCreate) -> dict[str, Any]:
        data: dict[str, Any] = {}

        url_str = str(body.url)
        # validate_url raises InvalidURLError (400) or SecurityPolicyViolationError (422) directly
        validate_url(url_str, allow_private=self._allow_private_urls)
        data["url"] = url_str

        data["name"] = body.name
        data["transport"] = body.transport
        if body.allowed_tools is not None:
            data["allowed_tools"] = body.allowed_tools

        api_key = getattr(body, "api_key", None)
        if api_key:
            if not self._encryption.is_available:
                raise UpstreamUnavailableError(
                    code="encryption-not-configured",
                    status=503,
                    detail="Хранилище API-ключей недоступно: шифрование не настроено",
                )
            data["api_key_encrypted"] = self._encryption.encrypt(api_key)
            data["api_key_hint"] = (
                f"{api_key[:4]}...{api_key[-4:]}" if len(api_key) > 8 else "***"
            )

        return data
