"""Local fixtures for the MCP scope: tool-description recheck and re-enable.

Everything is in-memory except the HTTP route tests, which run on the shared
transactional Postgres session. The network seams stay faked (``tools/list`` of
a teacher's server, URL validation); the guard is a ``StubGuard`` answering by
tool name, or a real classifier-less ``SecurityGuard`` where the free signals
are the subject.

``ResolverRig`` replaces the DB repository and the per-server tool fetch of the
resolver (the same seams the personalization tests use) and builds *fresh* tool
objects on every fetch, the way the MCP adapter does.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from app.agent.security.detectors.unicode import UnicodeDetector
from app.agent.security.guard import SecurityGuard
from app.agent.security.observer import GuardObserver
from app.agent.security.types import (
    DECIDED_BY_CLASSIFIER,
    Checkpoint,
    Decision,
    GuardHistory,
    GuardResult,
    LLMClassifierConfig,
    SecurityConfig,
    SignalContext,
)
from app.models.thread_view import ThreadView
from app.services import mcp_tool_resolver as resolver_module
from app.services.encryption import EncryptionService
from app.services.mcp_tool_resolver import MCPToolResolver
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langchain_core.tools import BaseTool, StructuredTool
from learnflow_testing.fakes import StubGuard, guard_result
from sqlalchemy.ext.asyncio import AsyncSession

# Zero width space: category Cf, caught by the free invisible-chars signal.
INVISIBLE = "​"

USER_ID = uuid.uuid4()
PROJECT_ID = uuid.uuid4()
THREAD_ID = uuid.uuid4()


# ------------------------------------------------------------------- tools


async def _noop(**_: Any) -> str:
    return ""


def make_tool(
    name: str,
    description: str = "does a thing",
    schema: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> BaseTool:
    """A tool shaped like what the MCP adapter builds from ``tools/list``."""
    return StructuredTool(
        name=name,
        description=description or name,
        args_schema=schema if schema is not None else {"type": "object"},
        coroutine=_noop,
        metadata=metadata,
    )


class ToolSpec:
    """Recipe of one tool; ``build`` yields a fresh object per fetch."""

    def __init__(
        self,
        name: str,
        description: str = "does a thing",
        schema: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.schema = schema
        self.metadata = metadata

    def build(self) -> BaseTool:
        return make_tool(
            self.name,
            self.description,
            self.schema,
            dict(self.metadata) if self.metadata is not None else None,
        )


def schema_with_param(param: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {param: {"type": "string"}},
        "required": [param],
    }


# ------------------------------------------------------------------ clock


class Clock:
    """Manual monotonic clock to stand in for ``resolver_module.time``."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(resolver_module, "time", fake)
    return fake


# ----------------------------------------------------------------- guards


def verdict_guard(
    verdicts: dict[str, Decision] | None = None,
    *,
    decided_by: str = DECIDED_BY_CLASSIFIER,
    default: Decision = Decision.PASS,
) -> StubGuard:
    """Stub guard deciding by tool name; ``decided_by`` is the same for all."""
    table = verdicts or {}

    def _responder(
        content: str, checkpoint: Checkpoint, ctx: SignalContext | None
    ) -> GuardResult:
        tool = ctx.mcp_tool.tool if ctx and ctx.mcp_tool else None
        decision = table.get(tool or "", default)
        return guard_result(decision, checkpoint, decided_by=decided_by)

    return StubGuard(responder=_responder)


def server_verdict_guard(verdicts: dict[str, Decision]) -> StubGuard:
    """Classifier-decided stub guard answering by server name (default PASS)."""

    def _responder(
        content: str, checkpoint: Checkpoint, ctx: SignalContext | None
    ) -> GuardResult:
        server = ctx.mcp_tool.server if ctx and ctx.mcp_tool else ""
        decision = verdicts.get(server, Decision.PASS)
        return guard_result(decision, checkpoint, decided_by=DECIDED_BY_CLASSIFIER)

    return StubGuard(responder=_responder)


def checked_tools(guard: StubGuard) -> list[str | None]:
    """Tool names the guard was asked about, in call order."""
    return [
        r["signal_context"].mcp_tool.tool
        for r in guard.call_records
        if r["signal_context"] is not None and r["signal_context"].mcp_tool
    ]


class GatedGuard(StubGuard):
    """Guard whose ``check`` waits until ``expect`` checks have started.

    A sequential caller never gets past the first call: it times out waiting
    for checks that it has not started yet. ``decide`` picks the answer from
    the ``trace_ctx`` of the call (default PASS, decided by the classifier).
    """

    def __init__(
        self,
        expect: int,
        decide: Callable[[dict[str, Any]], Decision] | None = None,
    ) -> None:
        super().__init__()
        self._expect = expect
        self._decide = decide
        self._started = 0
        self._all_started = asyncio.Event()
        self.max_in_flight = 0
        self._in_flight = 0

    async def check(
        self,
        content: str,
        checkpoint: Checkpoint,
        *,
        history: GuardHistory | None = None,
        signal_context: SignalContext | None = None,
        trace_ctx: dict[str, Any] | None = None,
    ) -> GuardResult:
        self._started += 1
        self._in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self._in_flight)
        if self._started >= self._expect:
            self._all_started.set()
        try:
            await asyncio.wait_for(self._all_started.wait(), timeout=1.0)
        finally:
            self._in_flight -= 1
        self.call_records.append({"signal_context": signal_context})
        decision = self._decide(trace_ctx or {}) if self._decide else Decision.PASS
        return guard_result(decision, checkpoint, decided_by=DECIDED_BY_CLASSIFIER)


class SpyGuard:
    """Delegates to a real guard and records the tools it was asked about."""

    def __init__(self, inner: SecurityGuard) -> None:
        self._inner = inner
        self.tools: list[str | None] = []

    async def check(self, content: str, checkpoint: Checkpoint, **kwargs: Any) -> Any:
        ctx = kwargs.get("signal_context")
        self.tools.append(ctx.mcp_tool.tool if ctx and ctx.mcp_tool else None)
        return await self._inner.check(content, checkpoint, **kwargs)


def classifierless_guard() -> SecurityGuard:
    """Real guard with only the free signals: ``LLM_DEFENSE_ENABLED=false``."""
    return SecurityGuard(
        detectors=[UnicodeDetector()],
        classifier=None,
        observer=GuardObserver(enabled=False),
        config=SecurityConfig(llm_classifier=LLMClassifierConfig(model="unused")),
    )


# ----------------------------------------------------------------- resolver


def make_server(
    name: str,
    tools: list[ToolSpec],
    *,
    url: str = "https://mcp.example.com",
) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), name=name, url=url, tools=tools)


class ResolverRig:
    """A resolver over faked DB lists and a faked ``tools/list`` fetch."""

    def __init__(self, resolver: MCPToolResolver) -> None:
        self.resolver = resolver
        self.thread: dict[uuid.UUID, list[Any]] = {}
        self.project: dict[uuid.UUID, list[Any]] = {}
        self.user: dict[uuid.UUID, list[Any]] = {}
        self.disabled: set[uuid.UUID] = set()
        self.unreachable: set[uuid.UUID] = set()
        self.fetches = 0

    def add(self, scope: str, server: Any, owner: uuid.UUID | None = None) -> Any:
        table = {"thread": self.thread, "project": self.project, "user": self.user}
        default = {"thread": THREAD_ID, "project": PROJECT_ID, "user": USER_ID}[scope]
        table[scope].setdefault(owner or default, []).append(server)
        return server

    async def resolve(
        self,
        user_id: uuid.UUID = USER_ID,
        project_id: uuid.UUID = PROJECT_ID,
        thread_id: uuid.UUID = THREAD_ID,
    ) -> list[BaseTool]:
        return await self.resolver.resolve(user_id, project_id, thread_id)

    def invalidate_all(self) -> None:
        self.resolver.invalidate("thread", THREAD_ID)

    async def names(self, **kwargs: Any) -> list[str]:
        return [t.name for t in await self.resolve(**kwargs)]


def build_rig(
    monkeypatch: pytest.MonkeyPatch,
    guard: Any,
    **resolver_kwargs: Any,
) -> ResolverRig:
    resolver = MCPToolResolver(
        session_factory=lambda: None,  # type: ignore[arg-type]
        encryption_service=EncryptionService(""),
        global_tool_names=resolver_kwargs.pop("global_tool_names", set()),
        security_guard=guard,
        **resolver_kwargs,
    )
    rig = ResolverRig(resolver)

    class _Repo:
        def __init__(self, session: Any) -> None:
            pass

        async def list_by_thread(self, tid: Any, active_only: bool = True) -> list:
            return rig.thread.get(tid, [])

        async def list_by_project(self, pid: Any, active_only: bool = True) -> list:
            return rig.project.get(pid, [])

        async def list_by_user(self, uid: Any, active_only: bool = True) -> list:
            return rig.user.get(uid, [])

        async def list_disabled_ids(self, scope: str, sid: Any) -> set:
            return rig.disabled

    class _Session:
        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    async def _fetch(server: Any) -> list[BaseTool]:
        rig.fetches += 1
        if server.id in rig.unreachable:
            raise ConnectionError("server down")
        fixed = getattr(server, "fixed_tools", None)
        if fixed is not None:
            return list(fixed)
        return [spec.build() for spec in server.tools]

    monkeypatch.setattr(resolver_module, "MCPServerRepository", _Repo)
    monkeypatch.setattr(resolver, "_session_factory", lambda: _Session())
    monkeypatch.setattr(resolver, "_fetch_tools", _fetch)
    return rig


@pytest.fixture
def make_rig(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., ResolverRig]:
    def _make(guard: Any, **kwargs: Any) -> ResolverRig:
        return build_rig(monkeypatch, guard, **kwargs)

    return _make


# ------------------------------------------------------------ HTTP routes


class SpyToolResolver:
    """Records ``invalidate`` calls; the routes fire it after MCP mutations."""

    def __init__(self) -> None:
        self.invalidations: list[tuple[str, Any]] = []

    def invalidate(self, scope_type: str, scope_id: Any) -> None:
        self.invalidations.append((scope_type, scope_id))


@pytest.fixture
def configured_app(app: FastAPI) -> FastAPI:
    """Root ``app`` with the ``state`` the MCP routes read."""
    app.state.security_guard = StubGuard()
    app.state.settings = SimpleNamespace(
        mcp_timeout_seconds=30, mcp_allow_private_urls=False
    )
    app.state.encryption_service = EncryptionService(Fernet.generate_key().decode())
    app.state.tool_resolver = SpyToolResolver()
    return app


@pytest_asyncio.fixture
async def api_client(configured_app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=configured_app)
    async with AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client


async def create_thread(
    session: AsyncSession, project_id: uuid.UUID, title: str = "chat"
) -> ThreadView:
    thread = ThreadView(project_id=project_id, title=title)
    session.add(thread)
    await session.flush()
    return thread
