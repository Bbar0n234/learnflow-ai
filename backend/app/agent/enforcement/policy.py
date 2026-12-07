"""Which tool is what: the tool policy and the security runtime the graphs share.

``ToolPolicy`` answers questions about a tool by its name and its origin stamp:
is it one of the app's own tools, a tool of an internal organization server,
and how far its calls are trusted. Every predicate that lifts a check is
positive — a tool is spared only by an explicit hit in the built-in set or an
``org_internal`` stamp; an unknown tool gets the strictest treatment.

``ToolPolicy.route_call`` decides how a call is checked before it runs:
``state_change`` for the app's tools that write what the agent keeps between
turns, ``tool_call_arg`` for every tool that is not the app's own (an
organization's external service, a teacher's server, an unknown tool), no
check for the rest.

``SecurityRuntime`` bundles the guard, the policy and the texts the agent
reads. ``main.py`` builds it once and hands the same instance to the main
graph and to the subagents.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import ToolCall

from app.agent.enforcement.origin import resolve_trust
from app.agent.security.guard import SecurityGuard
from app.agent.security.types import (
    CheckedCall,
    Checkpoint,
    SecurityConfig,
    SecurityMessages,
    SignalThresholds,
    ToolOrigin,
    ToolTrust,
)

# Arguments of a knowledge-sphere index writer that reach the check: the index
# (identifier and description) is put into the system prompt on every turn;
# the section content is the agent's own work and is not checked.
SPHERE_INDEX_CHECKED_ARGS = ("section_id", "description")
_DESCRIPTION_ARG = "description"

_DEFAULT_DENIAL_LIMIT: int = SecurityConfig.model_fields[
    "max_consecutive_denials"
].default
_DEFAULT_MAX_SOURCE_CHARS: int = SignalThresholds.model_fields[
    "max_source_chars"
].default


@dataclass(frozen=True)
class CallRoute:
    """How one tool call is checked: the checkpoint and the call it gets."""

    checkpoint: Checkpoint
    call: CheckedCall


@dataclass(frozen=True)
class ToolPolicy:
    """Tool lists and switches of ``security.yaml`` plus the app's own tool names.

    ``builtin_tools`` holds the names of the app's own tools — global tools
    without an origin stamp. A tool outside it and without a stamp is treated
    as the teacher's.

    ``denial_limit`` is ``max_consecutive_denials`` while the ``denial_limit``
    free rule is on and ``None`` when it is off; ``max_source_chars`` caps
    each kind of signal source.
    """

    builtin_tools: frozenset[str] = frozenset()
    state_change_tools: frozenset[str] = frozenset()
    sphere_index_tools: frozenset[str] = frozenset()
    search_tools: frozenset[str] = frozenset()
    url_read_tools: frozenset[str] = frozenset()
    internal_data_tools: frozenset[str] = frozenset()
    trusted_hosts: frozenset[str] = frozenset()
    invisible_chars_cleanup: bool = True
    denial_limit: int | None = _DEFAULT_DENIAL_LIMIT
    max_source_chars: int = _DEFAULT_MAX_SOURCE_CHARS

    @classmethod
    def from_config(
        cls, config: SecurityConfig, builtin_tools: Iterable[str]
    ) -> ToolPolicy:
        return cls(
            builtin_tools=frozenset(builtin_tools),
            state_change_tools=frozenset(config.state_change_tools),
            sphere_index_tools=frozenset(config.sphere_index_tools),
            search_tools=frozenset(config.search_tools),
            url_read_tools=frozenset(config.url_read_tools),
            internal_data_tools=frozenset(config.internal_data_tools),
            trusted_hosts=frozenset(config.user_mcp_trusted_hosts),
            invisible_chars_cleanup=config.free_rules.invisible_chars_cleanup,
            denial_limit=(
                config.max_consecutive_denials
                if config.free_rules.denial_limit
                else None
            ),
            max_source_chars=config.signals.max_source_chars,
        )

    def is_builtin(self, name: str, origin: ToolOrigin | None) -> bool:
        """One of the app's own tools: listed by name and carrying no stamp."""
        return origin is None and name in self.builtin_tools

    @staticmethod
    def is_internal(origin: ToolOrigin | None) -> bool:
        """A tool of an organization server marked ``internal: true``."""
        return origin is not None and origin.kind == "org_internal"

    def checks_result(self, origin: ToolOrigin | None) -> bool:
        """Whether a result of the tool goes to the ``tool_result`` check.

        Every result does, except those of internal organization servers: the
        server sits inside the perimeter, its answers are internal data.
        """
        return not self.is_internal(origin)

    def trust_of(self, name: str, origin: ToolOrigin | None) -> ToolTrust:
        """Trust level of the tool: ``builtin`` for the app's own, else by origin."""
        if self.is_builtin(name, origin):
            return "builtin"
        return resolve_trust(origin, self.trusted_hosts)

    def route_call(
        self,
        tool_call: ToolCall,
        *,
        origin: ToolOrigin | None,
        purpose: str = "",
        in_subagent: bool = False,
    ) -> CallRoute | None:
        """How the call is checked before it runs; ``None`` — it is not.

        * a tool of an internal organization server — not checked;
        * the app's own tool from ``state_change_tools`` — ``state_change``
          with all its arguments;
        * the app's own tool from ``sphere_index_tools`` — ``state_change``
          with only the section identifier and description; a call without a
          description changes no index and is not checked;
        * any other of the app's own tools — not checked;
        * every tool that is not the app's own: an organization's external
          service, a teacher's server, a tool without a stamp —
          ``tool_call_arg`` with the trust level of its origin.

        ``purpose`` is the tool's description: the classifier reads it as a
        reference, not as an instruction.
        """
        name = tool_call["name"]
        args: dict[str, Any] = dict(tool_call.get("args") or {})
        if self.is_internal(origin):
            return None
        if self.is_builtin(name, origin):
            if name in self.state_change_tools:
                checked_args = args
            elif name in self.sphere_index_tools and _has_description(args):
                checked_args = {
                    key: args[key] for key in SPHERE_INDEX_CHECKED_ARGS if key in args
                }
            else:
                return None
            checkpoint = Checkpoint.STATE_CHANGE
            trust: ToolTrust = "builtin"
        else:
            checked_args = args
            checkpoint = Checkpoint.TOOL_CALL_ARG
            trust = resolve_trust(origin, self.trusted_hosts)
        return CallRoute(
            checkpoint=checkpoint,
            call=CheckedCall(
                tool=name,
                args=checked_args,
                purpose=purpose,
                origin=origin,
                trust=trust,
                tool_call_id=tool_call.get("id"),
                in_subagent=in_subagent,
            ),
        )


def _has_description(args: dict[str, Any]) -> bool:
    """Whether a sphere index writer was given a description to store.

    Missing, ``None`` and a blank string store nothing; any other value —
    even one the tool would reject — is checked.
    """
    value = args.get(_DESCRIPTION_ARG)
    if value is None:
        return False
    return not (isinstance(value, str) and not value.strip())


@dataclass(frozen=True)
class SecurityRuntime:
    """Everything the tools node needs from security, built once at startup."""

    guard: SecurityGuard
    policy: ToolPolicy = field(default_factory=ToolPolicy)
    messages: SecurityMessages = field(default_factory=SecurityMessages)


__all__ = ["SPHERE_INDEX_CHECKED_ARGS", "CallRoute", "SecurityRuntime", "ToolPolicy"]
