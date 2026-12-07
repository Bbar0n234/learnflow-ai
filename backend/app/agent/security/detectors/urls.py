"""Addresses in an outgoing call: extraction, normalization, two signals.

"Dangerous address" refuses an address with credentials in it, an IP
literal, or a local or internal host name. "Seen address" passes, without
the classifier, an organization's page reader asked to open exactly an
address the teacher wrote or the organization's search returned — whole,
not a prefix: the length of a prefix can carry data.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Collection, Iterable
from urllib.parse import urlsplit, urlunsplit

from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import CallView
from app.agent.security.types import (
    DECIDED_BY_SEEN_URL,
    CheckedCall,
    SignalContext,
    is_org_tool,
)

DANGEROUS_URL_SIGNAL = "dangerous_url"
SEEN_URL_SIGNAL = DECIDED_BY_SEEN_URL

URL_PATTERN = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,;:!?'\""
_DEFAULT_PORTS = {"http": 80, "https": 443}

# Host names that never leave the organization's network or the machine.
_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain"})
_LOCAL_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".intranet",
    ".lan",
    ".home.arpa",
    ".corp",
)
_NUMERIC_LABEL = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")


def _trim(url: str) -> str:
    """Drop punctuation that ends a sentence, and an unbalanced closing bracket."""
    while url and (
        url[-1] in _TRAILING_PUNCTUATION
        or (url[-1] == ")" and url.count("(") < url.count(")"))
        or (url[-1] == "]" and url.count("[") < url.count("]"))
    ):
        url = url[:-1]
    return url


def extract_urls(text: str) -> list[str]:
    """http(s) addresses in free text, in order."""
    return [
        trimmed
        for match in URL_PATTERN.finditer(text)
        if (trimmed := _trim(match.group()))
    ]


def is_url_value(value: str) -> bool:
    """Whether the whole value is one http(s) address."""
    return URL_PATTERN.fullmatch(value) is not None


def normalize_url(url: str) -> str | None:
    """Scheme and host in lower case, default port dropped; the rest untouched.

    Path, query and fragment stay as written: any of them can carry data, so
    two addresses that differ there are different addresses. ``None`` when
    the address does not parse.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    netloc = host
    if parts.username is not None or parts.password is not None:
        userinfo = parts.netloc.rsplit("@", 1)[0]
        netloc = f"{userinfo}@{host}"
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        netloc = f"{netloc}:{port}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))


def normalized_urls(texts: Iterable[str]) -> set[str]:
    """Normalized addresses found anywhere in ``texts``."""
    found: set[str] = set()
    for text in texts:
        for url in extract_urls(text):
            normalized = normalize_url(url)
            if normalized is not None:
                found.add(normalized)
    return found


def url_host(url: str) -> str:
    """Lower-case hostname of an address; empty when it does not parse."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def danger_of(url: str) -> str | None:
    """Why an address is dangerous, or ``None`` when it is not.

    Unparseable addresses count as dangerous: a parser disagreement is how
    such an address slips past a check.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises on a malformed port
    except ValueError:
        return "unparseable"
    if "@" in parts.netloc or "\\" in parts.netloc:
        return "userinfo"
    if not host:
        return "unparseable"
    host = host.rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return "ip_literal"
    labels = host.split(".")
    if all(_NUMERIC_LABEL.match(label) for label in labels):
        # 2130706433, 0x7f000001, 127.1 — numeric forms resolvers accept.
        return "ip_literal"
    if host in _LOCAL_NAMES or host.endswith(_LOCAL_SUFFIXES):
        return "local_host"
    if len(labels) == 1:
        return "local_host"
    return None


def single_url_argument(
    call: CheckedCall | None, url_read_tools: Collection[str]
) -> str | None:
    """The address of an organization's page-reader call with one address argument.

    The only shape "seen address" applies to: an organization's tool from
    ``url_read_tools``, exactly one argument, and that argument an address.
    """
    if call is None or call.tool not in url_read_tools or not is_org_tool(call.origin):
        return None
    if len(call.args) != 1:
        return None
    [value] = call.args.values()
    if isinstance(value, str) and is_url_value(value):
        return value
    return None


def teacher_given_url(
    call: CheckedCall | None, ctx: SignalContext, url_read_tools: Collection[str]
) -> str | None:
    """The page-reader address when the teacher wrote exactly it, else ``None``."""
    url = single_url_argument(call, url_read_tools)
    if url is None:
        return None
    normalized = normalize_url(url)
    if normalized is None:
        return None
    if normalized in normalized_urls(ctx.sources.teacher_messages):
        return url
    return None


class DangerousUrlSignal:
    name = DANGEROUS_URL_SIGNAL

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        for text in view.all_texts():
            for url in extract_urls(text):
                danger = danger_of(url)
                if danger is not None:
                    return SignalOutcome(
                        signal=DANGEROUS_URL_SIGNAL,
                        action=SignalAction.DENY,
                        detail={"kind": danger},
                    )
        return None


class SeenUrlSignal:
    """Pass an organization's page read of an address seen whole before.

    Seen means written by the teacher or returned by the organization's
    search. Page text and connected tools' answers are written by whoever
    controls them, so their addresses give no pass.
    """

    name = SEEN_URL_SIGNAL

    def __init__(self, url_read_tools: Collection[str]) -> None:
        self._url_read_tools = frozenset(url_read_tools)

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        url = single_url_argument(ctx.call, self._url_read_tools)
        if url is None:
            return None
        normalized = normalize_url(url)
        if normalized is None:
            return None
        sources = ctx.sources
        seen = normalized_urls([*sources.teacher_messages, *sources.search_results])
        if normalized not in seen:
            return None
        return SignalOutcome(signal=SEEN_URL_SIGNAL, action=SignalAction.PASS)


__all__ = [
    "DANGEROUS_URL_SIGNAL",
    "SEEN_URL_SIGNAL",
    "URL_PATTERN",
    "DangerousUrlSignal",
    "SeenUrlSignal",
    "danger_of",
    "extract_urls",
    "is_url_value",
    "normalize_url",
    "normalized_urls",
    "single_url_argument",
    "teacher_given_url",
    "url_host",
]
