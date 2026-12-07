from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import structlog
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import SSEConnection, StreamableHttpConnection
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.enforcement.origin import origin_host, stamp_origin
from app.agent.security.types import (
    DECIDED_BY_CLASSIFIER,
    DECIDED_BY_FAIL_MODE,
    Checkpoint,
    Decision,
    GuardHistory,
    GuardResult,
    McpToolRef,
    SignalContext,
    ToolOrigin,
)
from app.infra.mcp import tool_definition
from app.models.mcp_server import ProjectMCPServer, ThreadMCPServer, UserMCPServer
from app.repositories.mcp_server import MCPServerRepository
from app.services.encryption import EncryptionService
from app.services.url_validator import mcp_no_redirect_client_factory, validate_url

logger = structlog.get_logger()

MAX_USER_TOOLS = 20
DEFAULT_CACHE_TTL_SECONDS = 300  # 5 minutes
# How long a tool list is cached when a tool was withheld because its check
# did not happen: the next turn should get the tool once the check is back.
UNCHECKED_CACHE_TTL_SECONDS = 15.0

# Cache key: (user_id, project_id, thread_id) as strings
_CacheKey = tuple[str, str, str]

_SCOPE_INDEX = {"user": 0, "project": 1, "thread": 2}

# Key of a checked definition: (server_id, tool_name).
_ToolKey = tuple[str, str]

_REMEMBERED_REJECTION = "remembered_rejection"

type _Server = UserMCPServer | ProjectMCPServer | ThreadMCPServer


class MetadataGuard(Protocol):
    """What the resolver needs from the guard: a check of a tool definition."""

    async def check(
        self,
        content: str,
        checkpoint: Checkpoint,
        *,
        history: GuardHistory | None = None,
        signal_context: SignalContext | None = None,
        trace_ctx: dict[str, Any] | None = None,
    ) -> GuardResult: ...


@dataclass(frozen=True)
class _Candidate:
    server: _Server
    tool: BaseTool
    key: _ToolKey
    text: str
    fingerprint: str


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def definition_text(definition: dict[str, Any]) -> str:
    """The text of one tool definition that goes to the guard, deterministic."""
    lines = [
        f"tool.name: {definition['name']}",
        f"tool.description: {definition['description']}",
        f"tool.input_schema: {_canonical_json(definition['inputSchema'])}",
    ]
    if definition["annotations"]:
        lines.append(f"tool.annotations: {_canonical_json(definition['annotations'])}")
    return "\n".join(lines)


def definition_fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class MCPToolResolver:
    """Resolves user MCP tools from DB servers with caching, dedup, and resource limits."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        encryption_service: EncryptionService,
        global_tool_names: set[str],
        mcp_timeout: int = 30,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        allow_private_urls: bool = False,
        *,
        security_guard: MetadataGuard,
    ) -> None:
        self._session_factory = session_factory
        self._encryption = encryption_service
        self._global_tool_names = global_tool_names
        self._mcp_timeout = mcp_timeout
        self._cache_ttl_seconds = cache_ttl_seconds
        self._allow_private_urls = allow_private_urls
        self._guard = security_guard
        # Scope combination -> (tools, monotonic time the entry expires at).
        self._cache: dict[_CacheKey, tuple[list[BaseTool], float]] = {}
        # Scope combinations whose latest resolution withheld a tool because
        # its check did not happen.
        self._unchecked: set[_CacheKey] = set()
        self._verified: dict[_ToolKey, str] = {}
        self._rejected: dict[_ToolKey, str] = {}

    async def resolve(
        self,
        user_id: uuid.UUID,
        project_id: uuid.UUID,
        thread_id: uuid.UUID,
    ) -> list[BaseTool]:
        """Resolve user MCP tools via additive merge: thread ∪ project ∪ user.

        Returns deduplicated tools list (max MAX_USER_TOOLS).
        Cached for ``cache_ttl_seconds`` per scope combination. A list that
        lacks a tool only because its check did not happen is cached for
        ``UNCHECKED_CACHE_TTL_SECONDS`` at most: a brief classifier outage
        must not take the tool away for the whole TTL.
        """
        key: _CacheKey = (str(user_id), str(project_id), str(thread_id))

        cached = self._cache.get(key)
        if cached is not None:
            tools, expires_at = cached
            if time.monotonic() < expires_at:
                return tools

        try:
            tools = await self._resolve_uncached(user_id, project_id, thread_id)
        except Exception:
            logger.warning("mcp tool resolution failed", exc_info=True)
            tools = []
            self._unchecked.discard(key)

        ttl = self._cache_ttl_seconds
        if key in self._unchecked:
            ttl = min(ttl, UNCHECKED_CACHE_TTL_SECONDS)
        self._cache[key] = (tools, time.monotonic() + ttl)
        return tools

    async def _resolve_uncached(
        self,
        user_id: uuid.UUID,
        project_id: uuid.UUID,
        thread_id: uuid.UUID,
    ) -> list[BaseTool]:
        async with self._session_factory() as session:
            repo = MCPServerRepository(session)

            thread_servers = await repo.list_by_thread(thread_id, active_only=True)
            project_servers = await repo.list_by_project(project_id, active_only=True)
            user_servers = await repo.list_by_user(user_id, active_only=True)

            # Collect disabled server IDs from cascade overrides
            project_disabled = await repo.list_disabled_ids("project", project_id)
            thread_disabled = await repo.list_disabled_ids("thread", thread_id)
            disabled_ids = project_disabled | thread_disabled

        # Collect tools with priority: thread > project > user
        seen_names: set[str] = set()
        selected: list[tuple[_Server, BaseTool]] = []

        scope_groups: list[tuple[list[Any], str]] = [
            (thread_servers, "thread"),
            (project_servers, "project"),
            (user_servers, "user"),
        ]
        for servers, scope_name in scope_groups:
            for server in servers:
                if server.id in disabled_ids:
                    continue
                try:
                    server_tools = await self._fetch_tools(server)
                    for tool in server_tools:
                        if tool.name in seen_names:
                            continue
                        if tool.name in self._global_tool_names:
                            continue
                        seen_names.add(tool.name)
                        selected.append((server, tool))
                except Exception:
                    logger.warning(
                        "mcp server unreachable",
                        server_name=server.name,
                        scope=scope_name,
                        exc_info=True,
                    )

        if len(selected) > MAX_USER_TOOLS:
            logger.warning(
                "user tools truncated to limit",
                total=len(selected),
                limit=MAX_USER_TOOLS,
            )
            selected = selected[:MAX_USER_TOOLS]

        all_tools, unchecked = await self._recheck(user_id, selected)
        key: _CacheKey = (str(user_id), str(project_id), str(thread_id))
        if unchecked:
            self._unchecked.add(key)
        else:
            self._unchecked.discard(key)

        if all_tools:
            logger.info(
                "mcp tools loaded",
                tool_count=len(all_tools),
                tool_names=[t.name for t in all_tools],
            )

        return all_tools

    async def _recheck(
        self,
        user_id: uuid.UUID,
        selected: list[tuple[_Server, BaseTool]],
    ) -> tuple[list[BaseTool], bool]:
        """Keep the tools whose definition passed the check; stamp their origin.

        A definition the classifier already passed (same fingerprint) is not
        checked again; one it rejected stays withheld. Only a classifier
        decision is remembered: a degraded or deterministic outcome is not.

        The flag tells whether a tool was withheld because its check did not
        happen (the check crashed, or the fail mode refused it) rather than
        because the check refused it.
        """
        guard = self._guard

        candidates: list[_Candidate] = []
        for server, tool in selected:
            text = definition_text(tool_definition(tool))
            candidates.append(
                _Candidate(
                    server=server,
                    tool=tool,
                    key=(str(server.id), tool.name),
                    text=text,
                    fingerprint=definition_fingerprint(text),
                )
            )

        to_check: list[_Candidate] = []
        allowed: set[_ToolKey] = set()
        for cand in candidates:
            if self._verified.get(cand.key) == cand.fingerprint:
                allowed.add(cand.key)
            elif self._rejected.get(cand.key) == cand.fingerprint:
                logger.warning(
                    "mcp tool withheld",
                    server_id=cand.key[0],
                    server=cand.server.name,
                    tool=cand.tool.name,
                    decided_by=_REMEMBERED_REJECTION,
                    remembered=True,
                )
            else:
                to_check.append(cand)

        unchecked = False
        if to_check:
            started = time.monotonic()
            results = await asyncio.gather(
                *(self._check_one(guard, user_id, cand) for cand in to_check),
                return_exceptions=True,
            )
            not_remembered = 0
            for cand, result in zip(to_check, results, strict=True):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, BaseException):
                    logger.error(
                        "mcp tool recheck crashed",
                        server_id=cand.key[0],
                        server=cand.server.name,
                        tool=cand.tool.name,
                        exc_info=result,
                    )
                    not_remembered += 1
                    unchecked = True
                    continue
                remembered = result.decided_by == DECIDED_BY_CLASSIFIER
                passed = result.decision == Decision.PASS
                if remembered and passed:
                    self._verified[cand.key] = cand.fingerprint
                    self._rejected.pop(cand.key, None)
                elif remembered:
                    self._rejected[cand.key] = cand.fingerprint
                    self._verified.pop(cand.key, None)
                else:
                    not_remembered += 1
                if passed:
                    allowed.add(cand.key)
                else:
                    if result.decided_by == DECIDED_BY_FAIL_MODE:
                        unchecked = True
                    logger.warning(
                        "mcp tool withheld",
                        server_id=cand.key[0],
                        server=cand.server.name,
                        tool=cand.tool.name,
                        decided_by=result.decided_by,
                        remembered=remembered,
                    )
            logger.info(
                "mcp tools rechecked",
                checked=len(to_check),
                passed=sum(1 for c in to_check if c.key in allowed),
                withheld=sum(1 for c in to_check if c.key not in allowed),
                not_remembered=not_remembered,
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        tools: list[BaseTool] = []
        for cand in candidates:
            if cand.key not in allowed:
                continue
            stamp_origin(
                cand.tool,
                ToolOrigin(
                    kind="user",
                    server=cand.server.name,
                    host=origin_host(cand.server.url),
                    server_id=str(cand.server.id),
                ),
            )
            tools.append(cand.tool)
        return tools, unchecked

    @staticmethod
    async def _check_one(
        guard: MetadataGuard, user_id: uuid.UUID, cand: _Candidate
    ) -> GuardResult:
        return await guard.check(
            cand.text,
            Checkpoint.MCP_METADATA,
            trace_ctx={
                "top_level": True,
                "scope": "mcp.recheck",
                "user_id": str(user_id),
            },
            signal_context=SignalContext(
                mcp_tool=McpToolRef(
                    server_id=cand.key[0],
                    server=cand.server.name,
                    tool=cand.tool.name,
                )
            ),
        )

    async def _fetch_tools(
        self,
        server: UserMCPServer | ProjectMCPServer | ThreadMCPServer,
    ) -> list[BaseTool]:
        """Fetch tools from a single MCP server with connection-time SSRF check."""
        # Connection-time SSRF validation (defense in depth)
        validate_url(server.url, allow_private=self._allow_private_urls)

        headers: dict[str, Any] = {}
        if server.api_key_encrypted and self._encryption.is_available:
            api_key = self._encryption.decrypt(server.api_key_encrypted)
            headers["Authorization"] = f"Bearer {api_key}"

        conn: SSEConnection | StreamableHttpConnection
        if server.transport == "sse":
            conn = SSEConnection(
                transport="sse",
                url=server.url,
                sse_read_timeout=float(self._mcp_timeout),
                httpx_client_factory=mcp_no_redirect_client_factory,
            )
            if headers:
                conn["headers"] = headers
        else:
            # StreamableHttpConnection.timeout expects timedelta; passing int is
            # accepted at runtime but mismatches the TypedDict annotation.
            conn = StreamableHttpConnection(
                transport="streamable_http",
                url=server.url,
                timeout=self._mcp_timeout,  # type: ignore[typeddict-item]
                httpx_client_factory=mcp_no_redirect_client_factory,
            )
            if headers:
                conn["headers"] = headers

        client = MultiServerMCPClient({server.name: conn})
        tools = await client.get_tools(server_name=server.name)

        # Filter by allowed_tools if configured
        if server.allowed_tools:
            allowed = set(server.allowed_tools)
            tools = [t for t in tools if t.name in allowed]

        return tools

    def invalidate(self, scope_type: str, scope_id: uuid.UUID) -> None:
        """Invalidate cache entries matching a scope.

        Called on MCP server CRUD operations. Targeted: only entries
        containing the given scope_id are removed.
        """
        idx = _SCOPE_INDEX.get(scope_type)
        if idx is None:
            return
        sid = str(scope_id)
        keys_to_remove = [k for k in self._cache if k[idx] == sid]
        for key in keys_to_remove:
            del self._cache[key]
            self._unchecked.discard(key)
        logger.debug(
            "mcp tool cache invalidated",
            scope=scope_type,
            scope_id=sid,
            cleared=len(keys_to_remove),
        )
