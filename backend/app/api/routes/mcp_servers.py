from __future__ import annotations

import uuid
from typing import Any, Literal

import structlog
from fastapi import APIRouter, HTTPException, Request
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import SSEConnection, StreamableHttpConnection

from app.api.deps import (
    CurrentUser,
    DBSession,
    PageParams,
    Pagination,
    UserProject,
    UserThread,
)
from app.api.schemas.mcp_servers import (
    InheritedMCPServer,
    MCPServerCreate,
    MCPServerListResponse,
    MCPServerResponse,
    MCPServerUpdate,
    TestConnectionResponse,
    ToggleInheritedRequest,
    ToggleInheritedResponse,
)
from app.models.mcp_server import (
    ProjectMCPServer,
    ThreadMCPServer,
    UserMCPServer,
)
from app.repositories.mcp_server import MCPServerRepository
from app.services.encryption import EncryptionService
from app.services.exceptions import InvalidURLError, SecurityPolicyViolationError
from app.services.mcp_server import McpServerService
from app.services.url_validator import mcp_no_redirect_client_factory, validate_url

logger = structlog.get_logger()

router = APIRouter(tags=["mcp-servers"])

MAX_SERVERS_PER_SCOPE = 5


def _get_encryption(request: Request) -> EncryptionService:
    return request.app.state.encryption_service


def _get_tool_resolver(request: Request) -> Any:
    return request.app.state.tool_resolver


def _build_mcp_service(request: Request, session: Any) -> McpServerService:
    return McpServerService(
        repo=MCPServerRepository(session),
        guard=request.app.state.security_guard,
        encryption=_get_encryption(request),
        mcp_timeout=request.app.state.settings.mcp_timeout_seconds,
        allow_private_urls=request.app.state.settings.mcp_allow_private_urls,
    )


async def _recheck_inherited_on_enable(
    *,
    request: Request,
    session: Any,
    scope: Literal["project", "thread"],
    scope_id: uuid.UUID,
    server_id: uuid.UUID,
    user_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Fetch and check an inherited server before it is switched back on.

    Only the off -> on move of an active server is checked. A server the caller
    may not inherit is a 404, so the check cannot be skipped by a foreign id.
    """
    repo = MCPServerRepository(session)
    if server_id not in await repo.list_disabled_ids(scope, scope_id):
        return
    owner_id = user_id
    owner_scope: Literal["user", "project"] = "user"
    server: UserMCPServer | ProjectMCPServer | None = None
    user_server = await repo.get_user_server(server_id)
    if user_server is not None and user_server.user_id == user_id:
        server = user_server
    elif scope == "thread":
        project_server = await repo.get_project_server(server_id)
        if project_server is not None and project_server.project_id == project_id:
            server = project_server
            owner_id = project_id
            owner_scope = "project"
    if server is None:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    if not server.is_active:
        return
    await _build_mcp_service(request, session).recheck_on_enable(
        scope=owner_scope, owner_id=owner_id, server=server
    )


def _page_slice[T](items: list[T], page: PageParams) -> tuple[list[T], int]:
    """In-memory pagination: списки ограничены MAX_SERVERS_PER_SCOPE."""
    return items[page.offset : page.offset + page.limit], len(items)


def _to_response(
    server: UserMCPServer | ProjectMCPServer | ThreadMCPServer,
) -> MCPServerResponse:
    return MCPServerResponse(
        id=server.id,
        name=server.name,
        transport=server.transport,
        url=server.url,
        has_api_key=server.api_key_encrypted is not None,
        api_key_hint=server.api_key_hint,
        allowed_tools=server.allowed_tools or [],
        is_active=server.is_active,
        created_at=server.created_at,
        updated_at=server.updated_at,
    )


def _to_inherited(
    server: UserMCPServer | ProjectMCPServer | ThreadMCPServer,
    disabled_ids: set[uuid.UUID],
) -> InheritedMCPServer:
    return InheritedMCPServer(
        id=server.id,
        name=server.name,
        transport=server.transport,
        url=server.url,
        has_api_key=server.api_key_encrypted is not None,
        api_key_hint=server.api_key_hint,
        is_active=server.is_active,
        is_disabled=server.id in disabled_ids,
    )


async def _test_connection(
    url: str,
    transport: str,
    api_key: str | None,
    timeout: int,
    *,
    allow_private_urls: bool = False,
) -> TestConnectionResponse:
    """Test MCP server connection."""
    try:
        validate_url(url, allow_private=allow_private_urls)
    except (InvalidURLError, SecurityPolicyViolationError) as e:
        # validate_url raises AppError subclasses (not ValueError): map the SSRF
        # / bad-URL rejection into the contract result instead of a 4xx.
        return TestConnectionResponse(success=False, error=e.detail)

    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        conn: SSEConnection | StreamableHttpConnection
        if transport == "sse":
            conn = SSEConnection(
                transport="sse",
                url=url,
                sse_read_timeout=float(timeout),
                httpx_client_factory=mcp_no_redirect_client_factory,
            )
            if headers:
                conn["headers"] = headers
        else:
            # StreamableHttpConnection.timeout expects timedelta; passing int is
            # accepted at runtime but mismatches the TypedDict annotation.
            conn = StreamableHttpConnection(
                transport="streamable_http",
                url=url,
                timeout=timeout,  # type: ignore[typeddict-item]
                httpx_client_factory=mcp_no_redirect_client_factory,
            )
            if headers:
                conn["headers"] = headers

        client = MultiServerMCPClient({"test": conn})
        tools = await client.get_tools(server_name="test")
        tool_names = [t.name for t in tools]
        return TestConnectionResponse(success=True, tools=tool_names)
    except Exception as e:
        logger.warning("mcp test connection failed", url=url, error=str(e))
        return TestConnectionResponse(
            success=False,
            error="Connection failed: server is unreachable or returned an error",
        )


# ====================== User-level ======================


@router.get("/users/me/mcp-servers", response_model=MCPServerListResponse)
async def list_user_servers(
    user: CurrentUser,
    session: DBSession,
    request: Request,
    page: Pagination,
) -> MCPServerListResponse:
    repo = MCPServerRepository(session)
    servers = await repo.list_by_user(user.id, active_only=False)
    items, total = _page_slice(servers, page)
    return MCPServerListResponse(
        items=[_to_response(s) for s in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post("/users/me/mcp-servers", response_model=MCPServerResponse, status_code=201)
async def create_user_server(
    body: MCPServerCreate,
    user: CurrentUser,
    session: DBSession,
    request: Request,
) -> MCPServerResponse:
    repo = MCPServerRepository(session)
    count = await repo.count_by_scope("user", user.id)
    if count >= MAX_SERVERS_PER_SCOPE:
        raise HTTPException(
            status_code=409,
            detail=f"Достигнут лимит: не более {MAX_SERVERS_PER_SCOPE} серверов",
        )
    service = _build_mcp_service(request, session)
    server = await service.guard_and_persist(
        scope="user", owner_id=user.id, payload=body
    )
    _get_tool_resolver(request).invalidate("user", user.id)
    return _to_response(server)


@router.put("/users/me/mcp-servers/{server_id}", response_model=MCPServerResponse)
async def update_user_server(
    server_id: uuid.UUID,
    body: MCPServerUpdate,
    user: CurrentUser,
    session: DBSession,
    request: Request,
) -> MCPServerResponse:
    repo = MCPServerRepository(session)
    server = await repo.get_user_server(server_id)
    if server is None or server.user_id != user.id:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    service = _build_mcp_service(request, session)
    server = await service.update_and_reguard(
        scope="user", owner_id=user.id, server=server, payload=body
    )
    _get_tool_resolver(request).invalidate("user", user.id)
    return _to_response(server)


@router.delete("/users/me/mcp-servers/{server_id}", status_code=204)
async def delete_user_server(
    server_id: uuid.UUID,
    user: CurrentUser,
    session: DBSession,
    request: Request,
) -> None:
    repo = MCPServerRepository(session)
    server = await repo.get_user_server(server_id)
    if server is None or server.user_id != user.id:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    await repo.cleanup_disables_for_server(server_id)
    await repo.delete(server)
    _get_tool_resolver(request).invalidate("user", user.id)


@router.post(
    "/users/me/mcp-servers/{server_id}/test",
    response_model=TestConnectionResponse,
)
async def test_user_server(
    server_id: uuid.UUID,
    user: CurrentUser,
    session: DBSession,
    request: Request,
) -> TestConnectionResponse:
    repo = MCPServerRepository(session)
    enc = _get_encryption(request)
    server = await repo.get_user_server(server_id)
    if server is None or server.user_id != user.id:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    api_key = None
    if server.api_key_encrypted and enc.is_available:
        api_key = enc.decrypt(server.api_key_encrypted)
    return await _test_connection(
        server.url,
        server.transport,
        api_key,
        request.app.state.settings.mcp_timeout_seconds,
        allow_private_urls=request.app.state.settings.mcp_allow_private_urls,
    )


# ====================== Project-level ======================


@router.get("/projects/{project_id}/mcp-servers", response_model=MCPServerListResponse)
async def list_project_servers(
    project: UserProject,
    user: CurrentUser,
    session: DBSession,
    request: Request,
    page: Pagination,
    include_inherited: bool = False,
) -> MCPServerListResponse:
    repo = MCPServerRepository(session)
    servers = await repo.list_by_project(project.id, active_only=False)
    inherited: list[InheritedMCPServer] = []
    if include_inherited:
        user_servers = await repo.list_by_user(user.id, active_only=False)
        disabled_ids = await repo.list_disabled_ids("project", project.id)
        inherited = [_to_inherited(s, disabled_ids) for s in user_servers]
    items, total = _page_slice(servers, page)
    return MCPServerListResponse(
        items=[_to_response(s) for s in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
        inherited=inherited,
    )


@router.post(
    "/projects/{project_id}/mcp-servers",
    response_model=MCPServerResponse,
    status_code=201,
)
async def create_project_server(
    body: MCPServerCreate,
    project: UserProject,
    session: DBSession,
    request: Request,
) -> MCPServerResponse:
    repo = MCPServerRepository(session)
    count = await repo.count_by_scope("project", project.id)
    if count >= MAX_SERVERS_PER_SCOPE:
        raise HTTPException(
            status_code=409,
            detail=f"Достигнут лимит: не более {MAX_SERVERS_PER_SCOPE} серверов",
        )
    service = _build_mcp_service(request, session)
    server = await service.guard_and_persist(
        scope="project", owner_id=project.id, payload=body
    )
    _get_tool_resolver(request).invalidate("project", project.id)
    return _to_response(server)


@router.put(
    "/projects/{project_id}/mcp-servers/{server_id}",
    response_model=MCPServerResponse,
)
async def update_project_server(
    server_id: uuid.UUID,
    body: MCPServerUpdate,
    project: UserProject,
    session: DBSession,
    request: Request,
) -> MCPServerResponse:
    repo = MCPServerRepository(session)
    server = await repo.get_project_server(server_id)
    if server is None or server.project_id != project.id:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    service = _build_mcp_service(request, session)
    server = await service.update_and_reguard(
        scope="project", owner_id=project.id, server=server, payload=body
    )
    _get_tool_resolver(request).invalidate("project", project.id)
    return _to_response(server)


@router.delete("/projects/{project_id}/mcp-servers/{server_id}", status_code=204)
async def delete_project_server(
    server_id: uuid.UUID,
    project: UserProject,
    session: DBSession,
    request: Request,
) -> None:
    repo = MCPServerRepository(session)
    server = await repo.get_project_server(server_id)
    if server is None or server.project_id != project.id:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    await repo.cleanup_disables_for_server(server_id)
    await repo.delete(server)
    _get_tool_resolver(request).invalidate("project", project.id)


@router.post(
    "/projects/{project_id}/mcp-servers/{server_id}/test",
    response_model=TestConnectionResponse,
)
async def test_project_server(
    server_id: uuid.UUID,
    project: UserProject,
    session: DBSession,
    request: Request,
) -> TestConnectionResponse:
    repo = MCPServerRepository(session)
    enc = _get_encryption(request)
    server = await repo.get_project_server(server_id)
    if server is None or server.project_id != project.id:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    api_key = None
    if server.api_key_encrypted and enc.is_available:
        api_key = enc.decrypt(server.api_key_encrypted)
    return await _test_connection(
        server.url,
        server.transport,
        api_key,
        request.app.state.settings.mcp_timeout_seconds,
        allow_private_urls=request.app.state.settings.mcp_allow_private_urls,
    )


# ====================== Project-level toggle ======================


@router.put(
    "/projects/{project_id}/mcp-servers/inherited/{server_id}/toggle",
    response_model=ToggleInheritedResponse,
)
async def toggle_project_inherited(
    server_id: uuid.UUID,
    body: ToggleInheritedRequest,
    project: UserProject,
    user: CurrentUser,
    session: DBSession,
    request: Request,
) -> ToggleInheritedResponse:
    repo = MCPServerRepository(session)
    if not body.disabled:
        await _recheck_inherited_on_enable(
            request=request,
            session=session,
            scope="project",
            scope_id=project.id,
            server_id=server_id,
            user_id=user.id,
            project_id=project.id,
        )
    await repo.set_disable("project", project.id, server_id, disabled=body.disabled)
    _get_tool_resolver(request).invalidate("project", project.id)
    return ToggleInheritedResponse(disabled=body.disabled)


# ====================== Thread-level ======================


@router.get(
    "/projects/{project_id}/chats/{chat_id}/mcp-servers",
    response_model=MCPServerListResponse,
)
async def list_thread_servers(
    thread: UserThread,
    project: UserProject,
    user: CurrentUser,
    session: DBSession,
    request: Request,
    page: Pagination,
    include_inherited: bool = False,
) -> MCPServerListResponse:
    repo = MCPServerRepository(session)
    servers = await repo.list_by_thread(thread.thread_id, active_only=False)
    inherited: list[InheritedMCPServer] = []
    if include_inherited:
        user_servers = await repo.list_by_user(user.id, active_only=False)
        project_servers = await repo.list_by_project(project.id, active_only=False)
        disabled_ids = await repo.list_disabled_ids("thread", thread.thread_id)
        all_inherited: list[UserMCPServer | ProjectMCPServer] = [
            *user_servers,
            *project_servers,
        ]
        inherited = [_to_inherited(s, disabled_ids) for s in all_inherited]
    items, total = _page_slice(servers, page)
    return MCPServerListResponse(
        items=[_to_response(s) for s in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
        inherited=inherited,
    )


@router.post(
    "/projects/{project_id}/chats/{chat_id}/mcp-servers",
    response_model=MCPServerResponse,
    status_code=201,
)
async def create_thread_server(
    thread: UserThread,
    body: MCPServerCreate,
    project: UserProject,
    session: DBSession,
    request: Request,
) -> MCPServerResponse:
    repo = MCPServerRepository(session)
    count = await repo.count_by_scope("thread", thread.thread_id)
    if count >= MAX_SERVERS_PER_SCOPE:
        raise HTTPException(
            status_code=409,
            detail=f"Достигнут лимит: не более {MAX_SERVERS_PER_SCOPE} серверов",
        )
    service = _build_mcp_service(request, session)
    server = await service.guard_and_persist(
        scope="thread", owner_id=thread.thread_id, payload=body
    )
    _get_tool_resolver(request).invalidate("thread", thread.thread_id)
    return _to_response(server)


@router.put(
    "/projects/{project_id}/chats/{chat_id}/mcp-servers/{server_id}",
    response_model=MCPServerResponse,
)
async def update_thread_server(
    server_id: uuid.UUID,
    thread: UserThread,
    body: MCPServerUpdate,
    project: UserProject,
    session: DBSession,
    request: Request,
) -> MCPServerResponse:
    repo = MCPServerRepository(session)
    server = await repo.get_thread_server(server_id)
    if server is None or server.thread_id != thread.thread_id:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    service = _build_mcp_service(request, session)
    server = await service.update_and_reguard(
        scope="thread", owner_id=thread.thread_id, server=server, payload=body
    )
    _get_tool_resolver(request).invalidate("thread", thread.thread_id)
    return _to_response(server)


@router.delete(
    "/projects/{project_id}/chats/{chat_id}/mcp-servers/{server_id}",
    status_code=204,
)
async def delete_thread_server(
    server_id: uuid.UUID,
    thread: UserThread,
    project: UserProject,
    session: DBSession,
    request: Request,
) -> None:
    repo = MCPServerRepository(session)
    server = await repo.get_thread_server(server_id)
    if server is None or server.thread_id != thread.thread_id:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    await repo.cleanup_disables_for_server(server_id)
    await repo.delete(server)
    _get_tool_resolver(request).invalidate("thread", thread.thread_id)


@router.post(
    "/projects/{project_id}/chats/{chat_id}/mcp-servers/{server_id}/test",
    response_model=TestConnectionResponse,
)
async def test_thread_server(
    server_id: uuid.UUID,
    thread: UserThread,
    project: UserProject,
    session: DBSession,
    request: Request,
) -> TestConnectionResponse:
    repo = MCPServerRepository(session)
    enc = _get_encryption(request)
    server = await repo.get_thread_server(server_id)
    if server is None or server.thread_id != thread.thread_id:
        raise HTTPException(status_code=404, detail="Сервер не найден")
    api_key = None
    if server.api_key_encrypted and enc.is_available:
        api_key = enc.decrypt(server.api_key_encrypted)
    return await _test_connection(
        server.url,
        server.transport,
        api_key,
        request.app.state.settings.mcp_timeout_seconds,
        allow_private_urls=request.app.state.settings.mcp_allow_private_urls,
    )


@router.put(
    "/projects/{project_id}/chats/{chat_id}/mcp-servers/inherited/{server_id}/toggle",
    response_model=ToggleInheritedResponse,
)
async def toggle_thread_inherited(
    server_id: uuid.UUID,
    thread: UserThread,
    body: ToggleInheritedRequest,
    project: UserProject,
    user: CurrentUser,
    session: DBSession,
    request: Request,
) -> ToggleInheritedResponse:
    repo = MCPServerRepository(session)
    if not body.disabled:
        await _recheck_inherited_on_enable(
            request=request,
            session=session,
            scope="thread",
            scope_id=thread.thread_id,
            server_id=server_id,
            user_id=user.id,
            project_id=project.id,
        )
    await repo.set_disable(
        "thread", thread.thread_id, server_id, disabled=body.disabled
    )
    _get_tool_resolver(request).invalidate("thread", thread.thread_id)
    return ToggleInheritedResponse(disabled=body.disabled)
