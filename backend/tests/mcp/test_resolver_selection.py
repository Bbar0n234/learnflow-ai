"""What the resolver checks and what it hands to the model.

Selection (name filter, merge priority, ``MAX_USER_TOOLS``) comes first, the
check second: a tool that will not be offered anyway is never sent to the
guard, and a rejected tool does not free its place for another one. Checks of
one resolve run in parallel. Every tool handed over carries its origin, so the
call checker can tell a teacher's tool from the organization's and look at the
host; the rest of the tool's metadata survives the stamp.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from app.agent.enforcement.origin import read_origin
from app.agent.security.types import Decision
from app.services.mcp_tool_resolver import MAX_USER_TOOLS
from structlog.testing import capture_logs

from tests.mcp.conftest import (
    GatedGuard,
    ResolverRig,
    ToolSpec,
    checked_tools,
    make_server,
    make_tool,
    verdict_guard,
)

pytestmark = pytest.mark.unit

RigFactory = Callable[..., ResolverRig]


# ------------------------------------------------------------- selection


async def test_resolve_builtin_named_tool_is_dropped_and_not_checked(
    make_rig: RigFactory,
) -> None:
    guard = verdict_guard()
    rig = make_rig(guard, global_tool_names={"web_search"})
    rig.add("user", make_server("srv", [ToolSpec("web_search"), ToolSpec("forecast")]))

    names = await rig.names()

    assert names == ["forecast"]
    assert checked_tools(guard) == ["forecast"]


async def test_resolve_duplicate_name_is_checked_once_for_the_winning_server(
    make_rig: RigFactory,
) -> None:
    guard = verdict_guard()
    rig = make_rig(guard)
    rig.add("thread", make_server("t", [ToolSpec("shared")]))
    rig.add("user", make_server("u", [ToolSpec("shared"), ToolSpec("u_only")]))

    names = await rig.names()

    assert names == ["shared", "u_only"]
    assert [
        (r["signal_context"].mcp_tool.server, r["signal_context"].mcp_tool.tool)
        for r in guard.call_records
    ] == [("t", "shared"), ("u", "u_only")]


async def test_resolve_tools_over_the_limit_are_dropped_and_not_checked(
    make_rig: RigFactory,
) -> None:
    guard = verdict_guard()
    rig = make_rig(guard)
    wanted = [f"tool-{i:02d}" for i in range(MAX_USER_TOOLS + 5)]
    rig.add("user", make_server("big", [ToolSpec(n) for n in wanted]))

    names = await rig.names()

    assert names == wanted[:MAX_USER_TOOLS]
    assert checked_tools(guard) == wanted[:MAX_USER_TOOLS]


async def test_resolve_rejected_tool_does_not_free_its_place_under_the_limit(
    make_rig: RigFactory,
) -> None:
    guard = verdict_guard({"tool-00": Decision.BLOCK})
    rig = make_rig(guard)
    wanted = [f"tool-{i:02d}" for i in range(MAX_USER_TOOLS + 1)]
    rig.add("user", make_server("big", [ToolSpec(n) for n in wanted]))

    names = await rig.names()

    assert names == wanted[1:MAX_USER_TOOLS]
    assert wanted[MAX_USER_TOOLS] not in checked_tools(guard)


async def test_resolve_rejected_tool_is_not_replaced_by_a_lower_priority_namesake(
    make_rig: RigFactory,
) -> None:
    """A thread tool that failed the check must not let the project's tool of
    the same name take its place: the name was claimed by the higher scope."""
    guard = verdict_guard({"shared": Decision.BLOCK})
    rig = make_rig(guard)
    rig.add("thread", make_server("t", [ToolSpec("shared", "from thread")]))
    rig.add("user", make_server("u", [ToolSpec("shared", "from user")]))

    names = await rig.names()

    assert names == []
    assert len(guard.calls) == 1


async def test_resolve_unreachable_server_does_not_stop_the_others_from_being_checked(
    make_rig: RigFactory,
) -> None:
    guard = verdict_guard()
    rig = make_rig(guard)
    down = rig.add("thread", make_server("down", [ToolSpec("lost")]))
    rig.add("user", make_server("up", [ToolSpec("forecast")]))
    rig.unreachable.add(down.id)

    names = await rig.names()

    assert names == ["forecast"]


# ------------------------------------------------------------- parallelism


async def test_resolve_checks_of_one_resolve_run_in_parallel(
    make_rig: RigFactory,
) -> None:
    guard = GatedGuard(expect=3)
    rig = make_rig(guard)
    rig.add(
        "user",
        make_server("srv", [ToolSpec("a"), ToolSpec("b"), ToolSpec("c")]),
    )

    names = await rig.names()

    # A sequential recheck would time out in the gate and withhold the tools.
    assert names == ["a", "b", "c"]
    assert guard.max_in_flight == 3


# ------------------------------------------------------------ origin stamp


async def test_resolve_served_tool_carries_the_origin_of_the_teachers_server(
    make_rig: RigFactory,
) -> None:
    rig = make_rig(verdict_guard())
    server = rig.add(
        "user",
        make_server(
            "Weather Co",
            [ToolSpec("forecast", metadata={"readOnlyHint": True})],
            url="https://MCP.Example.COM:8443/v1/mcp",
        ),
    )

    (tool,) = await rig.resolve()

    origin = read_origin(tool)
    assert origin is not None
    assert (origin.kind, origin.server, origin.host, origin.server_id) == (
        "user",
        "Weather Co",
        "mcp.example.com",
        str(server.id),
    )
    assert tool.metadata is not None
    assert tool.metadata["readOnlyHint"] is True


async def test_resolve_origin_is_stamped_on_tools_served_from_memory_too(
    make_rig: RigFactory,
) -> None:
    guard = verdict_guard()
    rig = make_rig(guard)
    rig.add("user", make_server("srv", [ToolSpec("forecast")]))
    await rig.resolve()
    guard.call_records.clear()

    rig.invalidate_all()
    (tool,) = await rig.resolve()

    assert guard.call_records == []
    assert read_origin(tool) is not None


async def test_resolve_withheld_tool_is_never_stamped_or_served(
    make_rig: RigFactory,
) -> None:
    rig = make_rig(verdict_guard({"evil": Decision.BLOCK}))
    server = rig.add("user", make_server("srv", [ToolSpec("evil")]))
    evil = make_tool("evil")
    server.fixed_tools = [evil]

    served = await rig.resolve()

    assert served == []
    assert read_origin(evil) is None


# ----------------------------------------------------------- observability


async def test_resolve_withheld_tool_is_logged_with_the_reason_and_no_security_event(
    make_rig: RigFactory,
) -> None:
    rig = make_rig(verdict_guard({"evil": Decision.BLOCK}))
    server = rig.add("user", make_server("srv", [ToolSpec("evil"), ToolSpec("ok")]))

    with capture_logs() as first:
        await rig.resolve()
    rig.invalidate_all()
    with capture_logs() as again:
        await rig.resolve()

    withheld = [e for e in first if e["event"] == "mcp tool withheld"]
    assert [(e["tool"], e["decided_by"], e["remembered"]) for e in withheld] == [
        ("evil", "classifier", True)
    ]
    assert withheld[0]["server_id"] == str(server.id)
    remembered = [e for e in again if e["event"] == "mcp tool withheld"]
    assert [(e["tool"], e["remembered"]) for e in remembered] == [("evil", True)]
    # The guard writes security events; the resolver's own records carry none.
    assert not [e for e in first + again if e.get("security_event")]
