"""Which tool is what: the tool policy and the security runtime the graphs share.

``ToolPolicy`` answers questions about a tool by its name and its origin stamp:
is it one of the app's own tools, a tool of an internal organization server,
and how far its calls are trusted. Every predicate that lifts a check is
positive — a tool is spared only by an explicit hit in the built-in set or an
``org_internal`` stamp; an unknown tool gets the strictest treatment.

``SecurityRuntime`` bundles the guard, the policy and the texts the agent
reads. ``main.py`` builds it once and hands the same instance to the main
graph and to the subagents.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from app.agent.enforcement.origin import resolve_trust
from app.agent.security.guard import SecurityGuard
from app.agent.security.types import (
    SecurityConfig,
    SecurityMessages,
    ToolOrigin,
    ToolTrust,
)


@dataclass(frozen=True)
class ToolPolicy:
    """Tool lists and switches of ``security.yaml`` plus the app's own tool names.

    ``builtin_tools`` holds the names of the app's own tools — global tools
    without an origin stamp. A tool outside it and without a stamp is treated
    as the teacher's.
    """

    builtin_tools: frozenset[str] = frozenset()
    state_change_tools: frozenset[str] = frozenset()
    sphere_index_tools: frozenset[str] = frozenset()
    search_tools: frozenset[str] = frozenset()
    url_read_tools: frozenset[str] = frozenset()
    internal_data_tools: frozenset[str] = frozenset()
    trusted_hosts: frozenset[str] = frozenset()
    invisible_chars_cleanup: bool = True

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


@dataclass(frozen=True)
class SecurityRuntime:
    """Everything the tools node needs from security, built once at startup."""

    guard: SecurityGuard
    policy: ToolPolicy = field(default_factory=ToolPolicy)
    messages: SecurityMessages = field(default_factory=SecurityMessages)


__all__ = ["SecurityRuntime", "ToolPolicy"]
