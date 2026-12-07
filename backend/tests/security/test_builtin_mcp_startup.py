"""Built-in MCP servers at startup: the description check and the origin stamp.

``_validate_builtin_mcp`` checks every enabled remote built-in server. A
server marked ``internal: true`` sits inside the perimeter: only its
availability is checked. A server refused because the check did not happen
(``fail_mode``) gets one more check; still undone — it stays off until a
restart and an error record says so. A refusal by the classifier or a signal
is final.

The lifespan stamps every built-in MCP tool with its origin: ``org_internal``
for an internal server, ``org_external`` otherwise. That stamp is what keeps
an organization's tool from being judged as the teacher's.

``fetch_remote_metadata`` is imported into ``app.main``'s namespace, so the
network seam is replaced there (same idiom as ``test_llm_defense_toggle.py``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
import structlog
from app import main as main_module
from app.agent.config import AgentConfig, MCPServerConfig, load_agent_config
from app.agent.enforcement.origin import read_origin
from app.agent.security.types import Checkpoint, Decision, SignalContext, ToolOrigin
from app.config import Settings
from fastapi import FastAPI
from langchain_core.tools import BaseTool, StructuredTool
from learnflow_testing.fakes import StubGuard, guard_result

pytestmark = pytest.mark.unit


def _server(
    *,
    internal: bool = False,
    url: str = "https://mcp.example.com",
    allowed_tools: tuple[str, ...] = ("search",),
) -> MCPServerConfig:
    return MCPServerConfig(
        enabled=True,
        transport="http",
        url=url,
        allowed_tools=list(allowed_tools),
        internal=internal,
    )


def _stub_fetch(
    monkeypatch: pytest.MonkeyPatch, *, unreachable: frozenset[str] = frozenset()
) -> list[str]:
    """Replace the remote ``tools/list``; returns the URLs it was asked for."""
    fetched: list[str] = []

    async def _fetch(url: str, *_args: Any, **_kwargs: Any) -> list[dict[str, str]]:
        fetched.append(url)
        if url in unreachable:
            raise ConnectionError("remote MCP unreachable")
        return [{"name": "search", "description": "web search"}]

    monkeypatch.setattr(main_module, "fetch_remote_metadata", _fetch)
    return fetched


def _answers(*decided_by: str) -> StubGuard:
    """A guard answering ``BLOCK`` decided by each value in turn, then ``PASS``."""
    queue = list(decided_by)

    def _respond(
        content: str, checkpoint: Checkpoint, ctx: SignalContext | None
    ) -> Any:
        if not queue:
            return guard_result(Decision.PASS, checkpoint)
        return guard_result(Decision.BLOCK, checkpoint, decided_by=queue.pop(0))

    return StubGuard(responder=_respond)


# --- internal servers ------------------------------------------------------------


async def test_validate_builtin_mcp_internal_server_is_not_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetched = _stub_fetch(monkeypatch)
    guard = StubGuard(Decision.BLOCK)

    disabled = await main_module._validate_builtin_mcp(
        {"wiki": _server(internal=True)},
        # StubGuard duck-types SecurityGuard.check; the parameter is annotated
        # with the concrete class.
        guard=guard,  # type: ignore[arg-type]
        timeout=5,
        recheck_delay=0,
    )

    assert disabled == set()
    assert guard.calls == []
    # Availability is still checked.
    assert fetched == ["https://mcp.example.com"]


async def test_validate_builtin_mcp_unreachable_internal_server_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch, unreachable=frozenset({"https://mcp.example.com"}))

    disabled = await main_module._validate_builtin_mcp(
        {"wiki": _server(internal=True)},
        guard=StubGuard(),  # type: ignore[arg-type]
        timeout=5,
        recheck_delay=0,
    )

    assert disabled == {"wiki"}


# --- one more check after fail_mode ----------------------------------------------


async def test_validate_builtin_mcp_fail_mode_refusal_rechecked_and_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch)
    guard = _answers("fail_mode")

    disabled = await main_module._validate_builtin_mcp(
        {"firecrawl": _server()},
        guard=guard,  # type: ignore[arg-type]
        timeout=5,
        recheck_delay=0,
    )

    assert disabled == set()
    assert [cp for _, cp in guard.calls] == [Checkpoint.MCP_METADATA] * 2
    # The same descriptions are checked again.
    assert guard.calls[0][0] == guard.calls[1][0]


async def test_validate_builtin_mcp_fail_mode_twice_disables_with_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch)
    guard = _answers("fail_mode", "fail_mode")

    with structlog.testing.capture_logs() as logs:
        disabled = await main_module._validate_builtin_mcp(
            {"firecrawl": _server()},
            guard=guard,  # type: ignore[arg-type]
            timeout=5,
            recheck_delay=0,
        )

    assert disabled == {"firecrawl"}
    assert len(guard.calls) == 2
    errors = [e for e in logs if e["log_level"] == "error"]
    assert len(errors) == 1
    assert errors[0]["name"] == "firecrawl"
    assert "restart" in errors[0]["event"]


@pytest.mark.parametrize("decided_by", ["classifier", "deny_signal:invisible_chars"])
async def test_validate_builtin_mcp_decided_refusal_is_not_rechecked(
    monkeypatch: pytest.MonkeyPatch, decided_by: str
) -> None:
    _stub_fetch(monkeypatch)
    guard = _answers(decided_by)

    with structlog.testing.capture_logs() as logs:
        disabled = await main_module._validate_builtin_mcp(
            {"firecrawl": _server()},
            guard=guard,  # type: ignore[arg-type]
            timeout=5,
            recheck_delay=0,
        )

    assert disabled == {"firecrawl"}
    assert len(guard.calls) == 1
    assert [e for e in logs if e["log_level"] == "error"] == []


async def test_validate_builtin_mcp_recheck_touches_only_the_undone_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch)

    def _respond(
        content: str, checkpoint: Checkpoint, ctx: SignalContext | None
    ) -> Any:
        if "flaky" in content:
            return guard_result(Decision.BLOCK, checkpoint, decided_by="fail_mode")
        return None

    guard = StubGuard(responder=_respond)

    disabled = await main_module._validate_builtin_mcp(
        {"flaky": _server(url="https://flaky.example.com"), "steady": _server()},
        guard=guard,  # type: ignore[arg-type]
        timeout=5,
        recheck_delay=0,
    )

    assert disabled == {"flaky"}
    checked = [content for content, _ in guard.calls]
    assert sum("flaky" in c for c in checked) == 2
    assert sum("flaky" not in c for c in checked) == 1


# --- origin stamps in the lifespan -----------------------------------------------


class _StartupCut(Exception):
    """Raised in place of the tool policy — the end of the tested path."""


class _FakeConnection:
    async def execute(self, statement: Any) -> None:
        return None

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _FakeEngine:
    def connect(self) -> _FakeConnection:
        return _FakeConnection()


class _FakePersistence:
    async def setup(self) -> None:
        return None


@asynccontextmanager
async def _fake_persistence(_url: str) -> AsyncIterator[_FakePersistence]:
    yield _FakePersistence()


def _mcp_tool(name: str) -> BaseTool:
    def _run(query: str) -> str:
        return query

    t = StructuredTool.from_function(func=_run, name=name, description=f"{name} tool")
    t.metadata = {"_meta": {"vendor": "x"}}
    return t


class _FakeMcpClient:
    def __init__(self, tools: dict[str, list[BaseTool]]) -> None:
        self._tools = tools

    async def get_tools(self, *, server_name: str) -> list[BaseTool]:
        return self._tools[server_name]


async def test_lifespan_stamps_builtin_mcp_tools_with_their_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The lifespan runs for real up to the tool policy: the stamps are put
    # right after the tools are fetched, and the policy is built from the
    # stamped pool. Infrastructure before that point is faked.
    servers = {
        "firecrawl": _server(
            url="https://MCP.Firecrawl.example:8443/mcp", allowed_tools=()
        ),
        "wiki": _server(
            internal=True, url="https://wiki.example.org/mcp", allowed_tools=()
        ),
    }
    tools = {
        "firecrawl": [_mcp_tool("search"), _mcp_tool("scrape")],
        "wiki": [_mcp_tool("search_wiki")],
    }
    real_load_agent_config = load_agent_config

    def _load_agent_config(*args: Any, **kwargs: Any) -> AgentConfig:
        config = real_load_agent_config(*args, **kwargs)
        return config.model_copy(update={"mcp_servers": servers})

    _stub_fetch(monkeypatch)
    monkeypatch.setattr(main_module, "load_agent_config", _load_agent_config)
    monkeypatch.setattr(main_module, "init_langfuse", lambda **_: False)
    monkeypatch.setattr(main_module, "setup_logging", lambda **_: None)
    monkeypatch.setattr(main_module, "create_engine", lambda _s: _FakeEngine())
    monkeypatch.setattr(main_module, "create_session_factory", lambda _e: None)

    async def _no_redis(_settings: Settings) -> None:
        return None

    monkeypatch.setattr(main_module, "create_redis", _no_redis)
    monkeypatch.setattr(main_module, "create_store", _fake_persistence)
    monkeypatch.setattr(main_module, "create_checkpointer", _fake_persistence)
    monkeypatch.setattr(
        main_module, "create_mcp_client", lambda *_a, **_k: _FakeMcpClient(tools)
    )
    monkeypatch.setenv("LLM_DEFENSE_ENABLED", "false")
    builtin_names: list[set[str]] = []

    class _CutPolicy:
        @classmethod
        def from_config(cls, _config: Any, names: set[str]) -> Any:
            builtin_names.append(set(names))
            raise _StartupCut

    monkeypatch.setattr(main_module, "ToolPolicy", _CutPolicy)

    with pytest.raises(_StartupCut):
        await main_module.lifespan(FastAPI()).__aenter__()

    external = ToolOrigin(
        kind="org_external", server="firecrawl", host="mcp.firecrawl.example"
    )
    internal = ToolOrigin(kind="org_internal", server="wiki", host="wiki.example.org")
    assert [read_origin(t) for t in tools["firecrawl"]] == [external, external]
    assert [read_origin(t) for t in tools["wiki"]] == [internal]
    # The stamp keeps the server's own metadata.
    assert all(
        t.metadata and t.metadata["_meta"] == {"vendor": "x"} for t in tools["wiki"]
    )
    # Stamped tools are not the app's own built-ins.
    [names] = builtin_names
    assert not names & {"search", "scrape", "search_wiki"}
