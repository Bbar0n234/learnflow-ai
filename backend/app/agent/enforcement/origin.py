"""Where a tool comes from: the origin stamp on ``tool.metadata`` and trust level."""

from __future__ import annotations

from collections.abc import Collection
from urllib.parse import urlsplit

import structlog
from langchain_core.tools import BaseTool
from pydantic import ValidationError

from app.agent.security.types import ToolOrigin, ToolTrust

logger = structlog.get_logger()

TOOL_ORIGIN_METADATA_KEY = "learnflow_origin"


def stamp_origin(tool: BaseTool, origin: ToolOrigin) -> None:
    """Put the origin on the tool, keeping the rest of its metadata."""
    tool.metadata = {
        **(tool.metadata or {}),
        TOOL_ORIGIN_METADATA_KEY: origin.model_dump(),
    }


def read_origin(tool: BaseTool | None) -> ToolOrigin | None:
    """The tool's origin; ``None`` when the stamp is missing or broken."""
    if tool is None or not tool.metadata:
        return None
    raw = tool.metadata.get(TOOL_ORIGIN_METADATA_KEY)
    if raw is None:
        return None
    try:
        return ToolOrigin.model_validate(raw)
    except ValidationError:
        logger.warning("tool origin stamp unreadable", tool=tool.name)
        return None


def origin_host(url: str | None) -> str:
    """Lowercase hostname of ``url`` without port and userinfo; ``""`` if none."""
    if not url:
        return ""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def resolve_trust(
    origin: ToolOrigin | None, trusted_hosts: Collection[str]
) -> ToolTrust:
    """Trust level of a call by the origin of its tool.

    An unstamped tool is the teacher's until proven otherwise. A teacher's
    server is trusted only when its host is listed exactly (case-insensitive);
    an empty host matches nothing. ``builtin`` is never returned here: the
    route of the app's own tools sets it.
    """
    if origin is None:
        return "user_untrusted"
    if origin.kind in ("org_internal", "org_external"):
        return "org"
    host = origin.host.lower()
    if host and host in {h.lower() for h in trusted_hosts}:
        return "user_trusted"
    return "user_untrusted"


__all__ = [
    "TOOL_ORIGIN_METADATA_KEY",
    "origin_host",
    "read_origin",
    "resolve_trust",
    "stamp_origin",
]
