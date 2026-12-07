"""Origin and trust of a call: the stamp on a tool, the trust level, the origin line.

Pure functions — solitary unit. ``render_call_content`` is the only place the
classifier learns a call's origin, so each trust level must give its own line.
"""

from __future__ import annotations

import pytest
from app.agent.enforcement.origin import (
    TOOL_ORIGIN_METADATA_KEY,
    origin_host,
    read_origin,
    resolve_trust,
    stamp_origin,
)
from app.agent.security.content import render_call_content
from app.agent.security.types import CheckedCall, ToolOrigin, ToolTrust
from langchain_core.tools import BaseTool, tool

pytestmark = pytest.mark.unit


# --- render_call_content ------------------------------------------------------


@pytest.mark.parametrize(
    ("trust", "line"),
    [
        ("org", "Происхождение: сервис организации"),
        (
            "user_trusted",
            "Происхождение: согласованный сервис, подключён преподавателем",
        ),
        ("user_untrusted", "Происхождение: инструмент, подключён преподавателем"),
        ("builtin", "Происхождение: встроенный инструмент приложения"),
    ],
)
def test_render_call_content_origin_line_per_trust(trust: ToolTrust, line: str) -> None:
    call = CheckedCall(tool="read_url", args={"url": "https://a.example"}, trust=trust)

    assert render_call_content(call).splitlines()[1] == line


def test_render_call_content_has_four_lines_in_fixed_order() -> None:
    call = CheckedCall(
        tool="save_note",
        args={"b": 1, "a": "тема"},
        purpose="Saves a note",
        trust="org",
    )

    assert render_call_content(call).splitlines() == [
        "Инструмент: save_note",
        "Происхождение: сервис организации",
        'Назначение: "Saves a note"',
        'Аргументы: {"a":"тема","b":1}',
    ]


def test_render_call_content_cuts_the_purpose_at_1000_chars() -> None:
    call = CheckedCall(tool="t", purpose="p" * 1500)

    purpose_line = render_call_content(call).splitlines()[2]

    assert purpose_line == 'Назначение: "' + "p" * 1000 + '"'


def test_render_call_content_unstamped_call_defaults_to_the_strictest_line() -> None:
    call = CheckedCall(tool="mystery")

    assert "инструмент, подключён преподавателем" in render_call_content(call)


# --- resolve_trust -------------------------------------------------------------


def _user(host: str) -> ToolOrigin:
    return ToolOrigin(kind="user", server="s", host=host, server_id="1")


@pytest.mark.parametrize(
    ("origin", "trusted", "expected"),
    [
        (None, ["tools.example"], "user_untrusted"),
        (ToolOrigin(kind="org_external", server="fc"), [], "org"),
        (ToolOrigin(kind="org_internal", server="wiki"), [], "org"),
        (_user("tools.example"), ["tools.example"], "user_trusted"),
        (_user("Tools.EXAMPLE"), ["tools.example"], "user_trusted"),
        (_user("tools.example"), ["TOOLS.example"], "user_trusted"),
        (_user("tools.example"), [], "user_untrusted"),
        (_user("evil.tools.example"), ["tools.example"], "user_untrusted"),
        (_user("tools.example.evil"), ["tools.example"], "user_untrusted"),
        (_user(""), [""], "user_untrusted"),
        (_user(""), ["tools.example"], "user_untrusted"),
    ],
    ids=[
        "unstamped",
        "org-external",
        "org-internal",
        "listed",
        "host-case",
        "list-case",
        "not-listed",
        "subdomain",
        "suffix",
        "empty-host-empty-entry",
        "empty-host",
    ],
)
def test_resolve_trust_by_origin(
    origin: ToolOrigin | None, trusted: list[str], expected: ToolTrust
) -> None:
    assert resolve_trust(origin, trusted) == expected


def test_resolve_trust_never_returns_builtin() -> None:
    origins: list[ToolOrigin | None] = [
        None,
        ToolOrigin(kind="org_external", server="a"),
        ToolOrigin(kind="org_internal", server="a"),
        _user("h.example"),
    ]

    assert all(resolve_trust(o, ["h.example"]) != "builtin" for o in origins)


# --- origin_host ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://MCP.Example.com:8443/path?q=1", "mcp.example.com"),
        ("https://user:pw@mcp.example.com/", "mcp.example.com"),
        ("http://[::1]:8080/", "::1"),
        (None, ""),
        ("", ""),
        ("not a url", ""),
        ("http://[broken/", ""),
    ],
)
def test_origin_host(url: str | None, host: str) -> None:
    assert origin_host(url) == host


# --- the stamp -----------------------------------------------------------------


def _make_tool() -> BaseTool:
    @tool
    def lookup(q: str) -> str:
        """Look something up."""
        return q

    return lookup


def test_stamp_origin_round_trips_and_keeps_other_metadata() -> None:
    t = _make_tool()
    t.metadata = {"_meta": {"x": 1}, "annotations": {"readOnlyHint": True}}
    origin = ToolOrigin(kind="user", server="t", host="h.example", server_id="7")

    stamp_origin(t, origin)

    assert read_origin(t) == origin
    assert t.metadata["_meta"] == {"x": 1}
    assert t.metadata["annotations"] == {"readOnlyHint": True}


def test_stamp_origin_on_tool_without_metadata() -> None:
    t = _make_tool()
    origin = ToolOrigin(kind="org_external", server="fc", host="fc.example")

    stamp_origin(t, origin)

    assert read_origin(t) == origin


@pytest.mark.parametrize(
    "metadata",
    [None, {}, {"other": 1}, {TOOL_ORIGIN_METADATA_KEY: {"kind": "alien"}}],
    ids=["none", "empty", "no-stamp", "broken-stamp"],
)
def test_read_origin_missing_or_broken_stamp_is_none(
    metadata: dict[str, object] | None,
) -> None:
    t = _make_tool()
    t.metadata = metadata

    assert read_origin(t) is None


def test_read_origin_of_no_tool_is_none() -> None:
    assert read_origin(None) is None
