"""Unit: ``ToolPolicy`` — which call is checked, at which checkpoint, with what trust.

The route of a call is the first decision of the call check: a tool that is
spared by mistake sends data out with no check at all, so every branch is
pinned here, including the ones that look alike — a teacher's tool that
borrows a built-in name, a sphere index write without a description, a tool
with no stamp. Pure functions over plain values; no graph, no guard.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.agent.enforcement.policy import CallRoute, ToolPolicy
from app.agent.security.config import load_security_config
from app.agent.security.types import Checkpoint, FreeRules, ToolOrigin
from langchain_core.messages import ToolCall

pytestmark = pytest.mark.unit

_ORG_EXTERNAL = ToolOrigin(kind="org_external", server="jina", host="mcp.jina.ai")
_ORG_INTERNAL = ToolOrigin(kind="org_internal", server="wiki", host="wiki.local")
_TEACHER = ToolOrigin(
    kind="user", server="notes", host="Notes.Example.org", server_id="srv-1"
)


def _policy(**overrides: Any) -> ToolPolicy:
    values: dict[str, Any] = {
        "builtin_tools": frozenset(
            {"save_user_memory", "create_section", "update_section", "read_file"}
        ),
        "state_change_tools": frozenset({"save_user_memory"}),
        "sphere_index_tools": frozenset({"create_section", "update_section"}),
        "trusted_hosts": frozenset({"notes.example.org"}),
    }
    values.update(overrides)
    return ToolPolicy(**values)


def _call(name: str, args: dict[str, Any] | None = None) -> ToolCall:
    return ToolCall(name=name, args=args or {}, id=f"id-{name}")


def _route(
    name: str,
    args: dict[str, Any] | None = None,
    *,
    origin: ToolOrigin | None = None,
    policy: ToolPolicy | None = None,
) -> CallRoute | None:
    return (policy or _policy()).route_call(_call(name, args), origin=origin)


def test_route_call_state_change_tool_goes_to_state_change_with_all_args() -> None:
    args = {"key": "lang", "value": "ru", "extra": 1}

    route = _route("save_user_memory", args)

    assert route is not None
    assert route.checkpoint is Checkpoint.STATE_CHANGE
    assert route.call.args == args
    assert route.call.trust == "builtin"


def test_route_call_sphere_index_tool_is_checked_on_id_and_description_only() -> None:
    route = _route(
        "create_section",
        {"section_id": "s1", "description": "Exam topics", "content": "long body"},
    )

    assert route is not None
    assert route.checkpoint is Checkpoint.STATE_CHANGE
    assert route.call.args == {"section_id": "s1", "description": "Exam topics"}
    assert route.call.trust == "builtin"


@pytest.mark.parametrize(
    "args",
    [
        {"section_id": "s1", "content": "new body"},
        {"section_id": "s1", "description": None},
        {"section_id": "s1", "description": ""},
        {"section_id": "s1", "description": "   "},
    ],
    ids=["missing", "none", "empty", "blank"],
)
def test_route_call_sphere_index_tool_without_description_is_not_checked(
    args: dict[str, Any],
) -> None:
    assert _route("update_section", args) is None


def test_route_call_sphere_index_tool_with_non_string_description_is_checked() -> None:
    route = _route("update_section", {"section_id": "s1", "description": 42})

    assert route is not None
    assert route.call.args == {"section_id": "s1", "description": 42}


def test_route_call_other_builtin_tool_is_not_checked() -> None:
    assert _route("read_file", {"path": "notes.md"}) is None


def test_route_call_internal_org_tool_is_not_checked() -> None:
    assert _route("wiki_search", {"q": "x"}, origin=_ORG_INTERNAL) is None


def test_route_call_internal_stamp_spares_even_a_state_change_name() -> None:
    assert _route("save_user_memory", {"key": "k"}, origin=_ORG_INTERNAL) is None


@pytest.mark.parametrize(
    ("name", "origin", "trust"),
    [
        ("search_web", _ORG_EXTERNAL, "org"),
        ("take_note", _TEACHER, "user_trusted"),
        (
            "take_note",
            _TEACHER.model_copy(update={"host": "evil.example.org"}),
            "user_untrusted",
        ),
        ("take_note", _TEACHER.model_copy(update={"host": ""}), "user_untrusted"),
        ("mystery_tool", None, "user_untrusted"),
        # A stamped tool is never the app's own, whatever its name.
        ("save_user_memory", _TEACHER, "user_trusted"),
        ("read_file", _ORG_EXTERNAL, "org"),
    ],
    ids=[
        "org-external",
        "teacher-trusted-host-any-case",
        "teacher-other-host",
        "teacher-empty-host",
        "unknown-unstamped",
        "teacher-under-state-change-name",
        "org-under-builtin-name",
    ],
)
def test_route_call_foreign_tool_goes_to_tool_call_arg_with_its_trust(
    name: str, origin: ToolOrigin | None, trust: str
) -> None:
    args = {"q": "x"}

    route = _route(name, args, origin=origin)

    assert route is not None
    assert route.checkpoint is Checkpoint.TOOL_CALL_ARG
    assert route.call.trust == trust
    assert route.call.args == args
    assert route.call.origin == origin


def test_route_call_carries_purpose_call_id_and_subagent_flag() -> None:
    route = _policy().route_call(
        _call("search_web", {"query": "q"}),
        origin=_ORG_EXTERNAL,
        purpose="Searches the web.",
        in_subagent=True,
    )

    assert route is not None
    assert (route.call.tool, route.call.purpose) == ("search_web", "Searches the web.")
    assert route.call.tool_call_id == "id-search_web"
    assert route.call.in_subagent is True


def test_route_call_empty_policy_checks_every_unstamped_tool() -> None:
    # With no built-in names known, nothing is spared: the safe default.
    route = _route("read_file", {"path": "x"}, policy=ToolPolicy())

    assert route is not None
    assert route.checkpoint is Checkpoint.TOOL_CALL_ARG
    assert route.call.trust == "user_untrusted"


@pytest.mark.parametrize(
    ("name", "origin", "trust"),
    [
        ("read_file", None, "builtin"),
        ("read_file", _ORG_EXTERNAL, "org"),
        ("mystery_tool", None, "user_untrusted"),
        ("take_note", _TEACHER, "user_trusted"),
    ],
)
def test_trust_of_builtin_by_name_else_by_origin(
    name: str, origin: ToolOrigin | None, trust: str
) -> None:
    assert _policy().trust_of(name, origin) == trust


def test_checks_result_every_origin_but_internal() -> None:
    policy = _policy()

    assert [
        policy.checks_result(origin)
        for origin in (None, _ORG_EXTERNAL, _TEACHER, _ORG_INTERNAL)
    ] == [True, True, True, False]


def test_from_config_reads_tool_lists_and_denial_limit() -> None:
    config = load_security_config()

    policy = ToolPolicy.from_config(config, ["read_file", "get_section"])

    assert policy.builtin_tools == frozenset({"read_file", "get_section"})
    assert policy.state_change_tools == frozenset(config.state_change_tools)
    assert policy.sphere_index_tools == frozenset(config.sphere_index_tools)
    assert policy.search_tools == frozenset(config.search_tools)
    assert policy.url_read_tools == frozenset(config.url_read_tools)
    assert policy.internal_data_tools == frozenset(config.internal_data_tools)
    assert policy.denial_limit == config.max_consecutive_denials
    assert policy.invisible_chars_cleanup is True


def test_from_config_denial_limit_switched_off_means_no_limit() -> None:
    config = load_security_config()
    config = config.model_copy(
        update={
            "free_rules": FreeRules(denial_limit=False, invisible_chars_cleanup=False)
        }
    )

    policy = ToolPolicy.from_config(config, [])

    assert policy.denial_limit is None
    assert policy.invisible_chars_cleanup is False


def test_from_config_trusted_hosts_come_from_the_config() -> None:
    config = load_security_config().model_copy(
        update={"user_mcp_trusted_hosts": ["notes.example.org"]}
    )

    policy = ToolPolicy.from_config(config, [])

    assert policy.trust_of("take_note", _TEACHER) == "user_trusted"
