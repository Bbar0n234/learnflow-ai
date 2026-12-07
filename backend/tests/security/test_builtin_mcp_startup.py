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

A built-in server missing from a run — held back by the check, or its tools
failed to load — does not stop the start. Its tool names leave the subagent
registry, a subagent with nothing left leaves it too, and with no subagent
left ``run_subagent`` is not given to the main agent.

``fetch_remote_metadata`` is imported into ``app.main``'s namespace, so the
network seam is replaced there (same idiom as ``test_llm_defense_toggle.py``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
import structlog
from app import main as main_module
from app.agent.config import (
    AgentConfig,
    LLMConfig,
    MCPServerConfig,
    SubagentsConfig,
    SubagentSpec,
    load_agent_config,
)
from app.agent.enforcement.origin import read_origin
from app.agent.security.guard import SecurityGuard
from app.agent.security.types import Checkpoint, Decision, SignalContext, ToolOrigin
from app.agent.subagents import RUN_SUBAGENT_TOOL_NAME, SubagentRunner
from app.config import Settings
from fastapi import FastAPI
from langchain_core.tools import BaseTool, StructuredTool
from learnflow_testing.fakes import StubGuard, guard_result
from learnflow_testing.workspace import runtime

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


async def _validate(servers: dict[str, MCPServerConfig], guard: StubGuard) -> set[str]:
    """``_validate_builtin_mcp`` with a stub guard, no recheck pause."""
    return await main_module._validate_builtin_mcp(
        servers,
        # StubGuard duck-types SecurityGuard.check; the parameter is annotated
        # with the concrete class, which has no Protocol to satisfy instead.
        guard=cast(SecurityGuard, guard),
        timeout=5,
        recheck_delay=0,
    )


# --- internal servers ------------------------------------------------------------


async def test_validate_builtin_mcp_internal_server_is_not_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetched = _stub_fetch(monkeypatch)
    guard = StubGuard(Decision.BLOCK)

    disabled = await _validate({"wiki": _server(internal=True)}, guard)

    assert disabled == set()
    assert guard.calls == []
    # Availability is still checked.
    assert fetched == ["https://mcp.example.com"]


async def test_validate_builtin_mcp_unreachable_internal_server_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch, unreachable=frozenset({"https://mcp.example.com"}))

    disabled = await _validate({"wiki": _server(internal=True)}, StubGuard())

    assert disabled == {"wiki"}


# --- one more check after fail_mode ----------------------------------------------


async def test_validate_builtin_mcp_fail_mode_refusal_rechecked_and_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_fetch(monkeypatch)
    guard = _answers("fail_mode")

    disabled = await _validate({"firecrawl": _server()}, guard)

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
        disabled = await _validate({"firecrawl": _server()}, guard)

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
        disabled = await _validate({"firecrawl": _server()}, guard)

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

    disabled = await _validate(
        {"flaky": _server(url="https://flaky.example.com"), "steady": _server()}, guard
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


def _fake_startup_infrastructure(
    monkeypatch: pytest.MonkeyPatch,
    mcp_client: Any,
    *,
    servers: dict[str, MCPServerConfig] | None = None,
    subagents: SubagentsConfig | None = None,
) -> None:
    """Fake everything the lifespan touches before its tool assembly.

    ``servers`` / ``subagents`` replace those sections of the real
    ``configs/agent.yaml``; left out, the shipped sections are kept.
    """
    real_load_agent_config = load_agent_config
    update: dict[str, Any] = {}
    if servers is not None:
        update["mcp_servers"] = servers
    if subagents is not None:
        update["subagents"] = subagents

    def _load_agent_config(*args: Any, **kwargs: Any) -> AgentConfig:
        config = real_load_agent_config(*args, **kwargs)
        return config.model_copy(update=update)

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
    monkeypatch.setattr(main_module, "create_mcp_client", lambda *_a, **_k: mcp_client)
    monkeypatch.setenv("LLM_DEFENSE_ENABLED", "false")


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
    _stub_fetch(monkeypatch)
    _fake_startup_infrastructure(monkeypatch, _FakeMcpClient(tools), servers=servers)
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


# --- a built-in server missing from the run --------------------------------------


_WEB_TOOLS = ("search_web", "read_url")


class _FailingMcpClient:
    async def get_tools(self, *, server_name: str) -> list[BaseTool]:
        raise ConnectionError(f"{server_name} tools/list failed")


class _StartupReached:
    """Stands in for ``GraphFactory``: records the main agent's tools, ends the run."""

    def __init__(self) -> None:
        self.global_tools: list[BaseTool] = []

    def __call__(self, **kwargs: Any) -> Any:
        self.global_tools = list(kwargs["global_tools"])
        raise _StartupCut

    def tool(self, name: str) -> BaseTool:
        [found] = [t for t in self.global_tools if t.name == name]
        return found

    @property
    def names(self) -> set[str]:
        return {t.name for t in self.global_tools}


def _hold_back(monkeypatch: pytest.MonkeyPatch, *servers: str) -> None:
    """``_validate_builtin_mcp`` answers that ``servers`` are held back."""

    async def _validate(*_args: Any, **_kwargs: Any) -> set[str]:
        return set(servers)

    monkeypatch.setattr(main_module, "_validate_builtin_mcp", _validate)


async def _start(monkeypatch: pytest.MonkeyPatch) -> _StartupReached:
    """Run the lifespan up to the graph factory; fail if it stops earlier."""
    reached = _StartupReached()
    monkeypatch.setattr(main_module, "GraphFactory", reached)
    with pytest.raises(_StartupCut):
        await main_module.lifespan(FastAPI()).__aenter__()
    return reached


def _records(logs: list[Any], event: str) -> list[Any]:
    return [e for e in logs if e["event"] == event]


_DROPPED = "subagent tools dropped: built-in mcp unavailable"
_NOT_REGISTERED = "run_subagent not registered: no subagent has tools"


async def test_lifespan_with_every_builtin_server_loaded_registers_run_subagent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Baseline for the cases below: the shipped registry resolves in full.
    _hold_back(monkeypatch)
    client = _FakeMcpClient({"jina": [_mcp_tool(n) for n in _WEB_TOOLS]})
    _fake_startup_infrastructure(monkeypatch, client)

    with structlog.testing.capture_logs() as logs:
        reached = await _start(monkeypatch)

    assert {*_WEB_TOOLS, RUN_SUBAGENT_TOOL_NAME} <= reached.names
    assert _records(logs, _DROPPED) == []
    assert _records(logs, _NOT_REGISTERED) == []


async def test_lifespan_starts_with_the_web_server_held_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The shipped registry: every subagent works through the web tools only.
    _hold_back(monkeypatch, "jina")
    _fake_startup_infrastructure(monkeypatch, _FakeMcpClient({}))
    shipped = load_agent_config().subagents
    assert shipped is not None and shipped.registry

    with structlog.testing.capture_logs() as logs:
        reached = await _start(monkeypatch)

    assert not reached.names & {*_WEB_TOOLS, RUN_SUBAGENT_TOOL_NAME}
    dropped = _records(logs, _DROPPED)
    assert [e["subagent"] for e in dropped] == [s.name for s in shipped.registry]
    assert all(e["log_level"] == "error" for e in dropped)
    assert all(e["subagent_disabled"] is True for e in dropped)
    assert all(e["unavailable_servers"] == ["jina"] for e in dropped)
    [not_registered] = _records(logs, _NOT_REGISTERED)
    assert not_registered["log_level"] == "error"
    assert not_registered["unavailable_servers"] == ["jina"]


async def test_lifespan_starts_when_the_web_server_tools_fail_to_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The description check let the server through; ``tools/list`` then failed.
    _hold_back(monkeypatch)
    _fake_startup_infrastructure(monkeypatch, _FailingMcpClient())

    with structlog.testing.capture_logs() as logs:
        reached = await _start(monkeypatch)

    assert not reached.names & {*_WEB_TOOLS, RUN_SUBAGENT_TOOL_NAME}
    assert _records(logs, _DROPPED)
    assert all(e["unavailable_servers"] == ["jina"] for e in _records(logs, _DROPPED))
    [not_registered] = _records(logs, _NOT_REGISTERED)
    assert not_registered["unavailable_servers"] == ["jina"]


def _spec(name: str, *tools: str) -> SubagentSpec:
    return SubagentSpec(
        name=name, description=f"{name} subagent", prompt="p", tools=list(tools)
    )


async def test_lifespan_partial_loss_serves_only_the_subagents_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subagents = SubagentsConfig(
        llm=LLMConfig(model="m"),
        registry=[
            _spec("web", *_WEB_TOOLS),
            _spec("mixed", "search_web", "load_skill"),
            _spec("local", "load_skill"),
        ],
    )
    _hold_back(monkeypatch, "jina")
    _fake_startup_infrastructure(monkeypatch, _FakeMcpClient({}), subagents=subagents)
    runner_configs: list[AgentConfig] = []

    def _recording_runner(**kwargs: Any) -> SubagentRunner:
        runner_configs.append(kwargs["agent_config"])
        return SubagentRunner(**kwargs)

    monkeypatch.setattr(main_module, "SubagentRunner", _recording_runner)

    reached = await _start(monkeypatch)

    run_subagent = reached.tool(RUN_SUBAGENT_TOOL_NAME)
    assert "- mixed: mixed subagent" in run_subagent.description
    assert "- local: local subagent" in run_subagent.description
    assert "- web:" not in run_subagent.description
    # The runner serves the cut registry, the mixed subagent without web tools.
    [served] = runner_configs
    assert served.subagents is not None
    assert {s.name: s.tools for s in served.subagents.registry} == {
        "mixed": ["load_skill"],
        "local": ["load_skill"],
    }
    # The model asking for the dropped type gets a refusal it can read.
    coroutine = cast(StructuredTool, run_subagent).coroutine
    assert coroutine is not None
    answer = await coroutine(agent_type="web", task="find it", runtime=runtime())
    assert isinstance(answer, str)
    assert answer.startswith("Unknown subagent type 'web'")
    assert "mixed" in answer and "local" in answer


async def test_lifespan_with_an_empty_registry_keeps_run_subagent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An empty registry is not "every subagent lost its tools": the tool
    # stays, as before the missing-server handling existed.
    subagents = SubagentsConfig(llm=LLMConfig(model="m"), registry=[])
    _hold_back(monkeypatch, "jina")
    _fake_startup_infrastructure(monkeypatch, _FakeMcpClient({}), subagents=subagents)

    with structlog.testing.capture_logs() as logs:
        reached = await _start(monkeypatch)

    assert RUN_SUBAGENT_TOOL_NAME in reached.names
    assert "(none configured)" in reached.tool(RUN_SUBAGENT_TOOL_NAME).description
    assert _records(logs, _NOT_REGISTERED) == []
