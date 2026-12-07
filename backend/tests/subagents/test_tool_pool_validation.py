"""Fail-fast validation of subagent ``tools`` against the built-in pool.

``app.main._validate_subagent_tool_pool`` runs at startup: an unknown tool
name in any spec — or an empty ``tools`` list (every subagent is a ReAct
agent; there is no toolless form) — is a config error (same severity as any
typo in ``configs/*.yaml``) and must abort the boot, not surface lazily on
the first ``run_subagent`` call. Pure function over a name->tool dict —
solitary unit.

A built-in MCP server can be missing from the pool on a given run (held back
by the description check, or its tools failed to load). Its tool names then
cannot be told from a typo, so with ``unavailable_servers`` set an unknown
name no longer aborts the boot: it is dropped from the spec with an error
record, and a spec left with no tools is dropped from the registry. The
function returns the registry the runner serves — a copy; the loaded config
stays as it was.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any, cast

import pytest
import structlog
from app.agent.config import LLMConfig, SubagentsConfig, SubagentSpec
from app.main import _validate_subagent_tool_pool

pytestmark = pytest.mark.unit


class _NamedTool:
    def __init__(self, name: str) -> None:
        self.name = name


def _config(*specs: SubagentSpec) -> SubagentsConfig:
    return SubagentsConfig(llm=LLMConfig(model="m"), registry=list(specs))


def _pool(*names: str) -> Any:
    # The validator only reads ``name in pool`` keys — duck-typed values suffice.
    return {name: _NamedTool(name) for name in names}


def test_all_names_resolving_passes() -> None:
    config = _config(
        SubagentSpec(name="r", description="d", prompt="p", tools=["search", "scrape"]),
        SubagentSpec(name="j", description="d", prompt="p", tools=["search"]),
    )

    # No exception -> startup would proceed.
    _validate_subagent_tool_pool(config, cast(Any, _pool("search", "scrape")))


def test_empty_tools_aborts_startup() -> None:
    """Every subagent is a ReAct agent — a toolless spec is a config error."""
    config = _config(
        SubagentSpec(name="bare", description="d", prompt="p", tools=[]),
    )

    with pytest.raises(RuntimeError) as exc_info:
        _validate_subagent_tool_pool(config, cast(Any, _pool("search")))

    message = str(exc_info.value)
    assert "bare" in message
    assert "non-empty" in message


def test_unknown_tool_name_aborts_startup() -> None:
    config = _config(
        SubagentSpec(name="r", description="d", prompt="p", tools=["search", "ghost"]),
    )

    with pytest.raises(RuntimeError) as exc_info:
        _validate_subagent_tool_pool(config, cast(Any, _pool("search")))

    # The message pins the offending spec and the unknown name.
    assert "ghost" in str(exc_info.value)
    assert "r" in str(exc_info.value)


def test_all_offending_specs_are_aggregated_in_one_error() -> None:
    config = _config(
        SubagentSpec(name="r1", description="d", prompt="p", tools=["missing_a"]),
        SubagentSpec(name="r2", description="d", prompt="p", tools=["missing_b"]),
    )

    with pytest.raises(RuntimeError) as exc_info:
        _validate_subagent_tool_pool(config, cast(Any, _pool("search")))

    # Both offenders reported at once — one boot, one full error, not first-only.
    message = str(exc_info.value)
    assert "missing_a" in message and "missing_b" in message


def test_empty_registry_passes_and_stays_empty() -> None:
    config = _config()

    served = _validate_subagent_tool_pool(config, cast(Any, _pool("search")))

    assert served.registry == []


def test_all_names_resolving_returns_the_registry_unchanged() -> None:
    config = _config(
        SubagentSpec(name="r", description="d", prompt="p", tools=["search"]),
    )

    served = _validate_subagent_tool_pool(
        config, cast(Any, _pool("search")), unavailable_servers={"jina"}
    )

    assert served.registry == config.registry


# --- a built-in server missing from the pool -------------------------------------


def _error_records(
    logs: list[MutableMapping[str, Any]],
) -> list[MutableMapping[str, Any]]:
    return [e for e in logs if e["log_level"] == "error"]


def test_missing_server_drops_unknown_names_and_keeps_the_rest() -> None:
    config = _config(
        SubagentSpec(
            name="r", description="d", prompt="p", tools=["search_web", "load_skill"]
        ),
    )

    with structlog.testing.capture_logs() as logs:
        served = _validate_subagent_tool_pool(
            config, cast(Any, _pool("load_skill")), unavailable_servers={"jina"}
        )

    [spec] = served.registry
    assert spec.name == "r"
    assert spec.tools == ["load_skill"]
    [record] = _error_records(logs)
    assert record["event"] == "subagent tools dropped: built-in mcp unavailable"
    assert record["subagent"] == "r"
    assert record["dropped_tools"] == ["search_web"]
    assert record["unavailable_servers"] == ["jina"]
    assert record["subagent_disabled"] is False


def test_missing_server_leaves_the_loaded_config_untouched() -> None:
    spec = SubagentSpec(
        name="r", description="d", prompt="p", tools=["search_web", "load_skill"]
    )
    config = _config(spec)

    served = _validate_subagent_tool_pool(
        config, cast(Any, _pool("load_skill")), unavailable_servers={"jina"}
    )

    assert served is not config
    assert config.registry == [spec]
    assert spec.tools == ["search_web", "load_skill"]


def test_subagent_left_without_tools_is_dropped_from_the_registry() -> None:
    config = _config(
        SubagentSpec(
            name="web", description="d", prompt="p", tools=["search_web", "read_url"]
        ),
        SubagentSpec(name="local", description="d", prompt="p", tools=["load_skill"]),
    )

    with structlog.testing.capture_logs() as logs:
        served = _validate_subagent_tool_pool(
            config,
            cast(Any, _pool("load_skill")),
            unavailable_servers={"jina", "firecrawl"},
        )

    assert [s.name for s in served.registry] == ["local"]
    [record] = _error_records(logs)
    assert record["subagent"] == "web"
    assert record["dropped_tools"] == ["search_web", "read_url"]
    # Sorted, so the record reads the same on every run.
    assert record["unavailable_servers"] == ["firecrawl", "jina"]
    assert record["subagent_disabled"] is True


def test_every_subagent_without_tools_leaves_an_empty_registry() -> None:
    config = _config(
        SubagentSpec(name="a", description="d", prompt="p", tools=["search_web"]),
        SubagentSpec(name="b", description="d", prompt="p", tools=["read_url"]),
    )

    with structlog.testing.capture_logs() as logs:
        served = _validate_subagent_tool_pool(
            config, cast(Any, _pool("load_skill")), unavailable_servers={"jina"}
        )

    assert served.registry == []
    assert [e["subagent"] for e in _error_records(logs)] == ["a", "b"]


def test_empty_tools_aborts_startup_even_with_a_missing_server() -> None:
    """A toolless spec is a config error whatever the pool holds this run."""
    config = _config(
        SubagentSpec(name="bare", description="d", prompt="p", tools=[]),
        SubagentSpec(name="web", description="d", prompt="p", tools=["search_web"]),
    )

    with pytest.raises(RuntimeError) as exc_info:
        _validate_subagent_tool_pool(
            config, cast(Any, _pool("load_skill")), unavailable_servers={"jina"}
        )

    assert "bare" in str(exc_info.value)
    assert "non-empty" in str(exc_info.value)


def test_unknown_name_without_a_missing_server_writes_no_drop_record() -> None:
    config = _config(
        SubagentSpec(name="r", description="d", prompt="p", tools=["ghost"]),
    )

    with structlog.testing.capture_logs() as logs, pytest.raises(RuntimeError):
        _validate_subagent_tool_pool(
            config, cast(Any, _pool("search")), unavailable_servers=()
        )

    assert _error_records(logs) == []
