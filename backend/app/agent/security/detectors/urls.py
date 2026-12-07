"""Addresses in an outgoing call: extraction, normalization, two signals.

"Dangerous address" refuses an address with credentials in it, an IP
literal, or a local or internal host name. A page reader's address argument
is read whole: a value without a scheme is the address it would open, and a
scheme other than http(s) is refused. "Seen address" passes, without the
classifier, an organization's page reader asked to open exactly an address
the teacher wrote or the organization's search returned as a result link —
whole, not a prefix: the length of a prefix can carry data.

A host is read in two forms, and the wide one only ever refuses. To judge
danger, :func:`normalize_host` folds everything a client might: full-width
digits, a percent-encoded letter, an internationalized name. To tell whether
an address was seen, :func:`comparable_host` changes nothing but the letter
case and the punycode spelling of a label: two names that some client would
resolve differently (``straße.de`` and ``strasse.de``) are two addresses, and
one of them being seen gives the other no pass.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from collections.abc import Collection, Iterable
from urllib.parse import unquote, urlsplit, urlunsplit

from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import CallView
from app.agent.security.types import (
    DECIDED_BY_SEEN_URL,
    CheckedCall,
    SignalContext,
    SignalSources,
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

# Characters that end a host or cannot be in one. An address is split before
# its host is decoded, so a percent-escape is the only way they get here.
_NOT_IN_HOST = re.compile(r"[\s/\\?#@%\x00-\x1f\x7f]")
# The dots that separate the labels of an internationalized name.
_LABEL_DOTS = re.compile("[.\u3002\uff0e\uff61]")
# Prefix of a label written in punycode.
_ACE_PREFIX = "xn--"

# Names of a page reader's arguments that hold the address to open.
ADDRESS_ARGUMENTS = frozenset({"url", "urls", "uri"})

_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):")
_HTTP_SCHEMES = frozenset({"http", "https"})
# ``host:8080/path`` — what follows the colon is a port, not a scheme's body.
_PORT_THEN_REST = re.compile(r"[0-9]{1,5}(?:[/?#]|$)")
# Leading and trailing characters a client drops from an address, and the
# ones it drops from the middle.
_ADDRESS_EDGES = "".join(map(chr, range(0x21)))
_ADDRESS_REMOVED = str.maketrans("", "", "\t\r\n")

_CLOSING_BRACKETS = {")": "(", "]": "["}


def _trim(url: str) -> str:
    """Drop punctuation that ends a sentence, and an unbalanced closing bracket.

    One pass from the end: the brackets are counted once, and a dropped
    closing bracket lowers its count.
    """
    closed = {bracket: url.count(bracket) for bracket in _CLOSING_BRACKETS}
    opened = {
        bracket: url.count(opening) for bracket, opening in _CLOSING_BRACKETS.items()
    }
    end = len(url)
    while end:
        last = url[end - 1]
        if last in closed and opened[last] < closed[last]:
            closed[last] -= 1
        elif last not in _TRAILING_PUNCTUATION:
            break
        end -= 1
    return url[:end]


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


def _ascii_host(host: str) -> str:
    """An internationalized name in its ASCII form, every dot variant a dot.

    The IDNA codec also drops the characters a resolver ignores (a soft
    hyphen inside ``localhost``). A name it rejects — an empty or overlong
    label, a label mixing writing directions — is converted label by label
    instead: it stays comparable, and a numeric or local name under it is
    still seen.
    """
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return ".".join(
            label
            if label.isascii()
            else f"xn--{label.encode('punycode').decode('ascii')}"
            for label in _LABEL_DOTS.split(host)
        )


def normalize_host(host: str) -> str | None:
    """The host a client might connect to; ``None`` when it is not a host name.

    Percent-escapes are decoded, compatibility characters are folded (NFKC:
    full-width and circled digits become digits), letters are lowered and an
    internationalized name becomes its ASCII form. An IPv6 literal is only
    lowered. The form is for judging danger only: it folds names together
    that are not the same name everywhere.
    """
    host = unquote(host)
    if ":" in host:
        return host.lower()
    ascii_host = _ascii_host(unicodedata.normalize("NFKC", host).lower())
    if not ascii_host.strip(".") or _NOT_IN_HOST.search(ascii_host):
        return None
    return ascii_host


def _unicode_label(label: str) -> str:
    """A punycode label as the Unicode label it encodes, any other as written.

    Decoded only when the label is the one spelling of that Unicode label —
    it encodes back to itself — so no two different labels come out equal.
    """
    if not label.startswith(_ACE_PREFIX):
        return label
    encoded = label[len(_ACE_PREFIX) :]
    try:
        decoded = encoded.encode("ascii").decode("punycode")
        if decoded.isascii() or decoded.encode("punycode").decode("ascii") != encoded:
            return label
    except UnicodeError:
        return label
    return decoded


def comparable_host(host: str) -> str | None:
    """The host in the form two addresses are compared in; ``None`` when empty.

    Letters are lowered and a punycode label is read as the Unicode label it
    spells, nothing else: no percent-decoding, no compatibility folding, no
    IDNA mapping. The comparison lets a call pass without the classifier, so
    it must not take one name for another that a client could resolve
    differently.
    """
    host = host.lower()
    if not host.strip("."):
        return None
    if ":" in host:
        return host
    return ".".join(_unicode_label(label) for label in host.split("."))


def normalize_url(url: str) -> str | None:
    """An address in the form "seen" addresses are compared in.

    Scheme lowered, host as :func:`comparable_host` reads it, default port
    dropped. Path, query and fragment stay as written: any of them can carry
    data, so two addresses that differ there are different addresses.
    ``None`` when the address does not parse.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = comparable_host(parts.hostname or "")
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


def normalized_addresses(urls: Iterable[str]) -> set[str]:
    """Normal forms of whole addresses; the ones that do not parse are left out."""
    return {
        normalized for url in urls if (normalized := normalize_url(url)) is not None
    }


def seen_addresses(sources: SignalSources) -> set[str]:
    """Addresses a page read may open without the classifier, normalized.

    Any address in the teacher's messages, and the result links of the
    organization's search — not every address in the search output: a title
    and a snippet are written by the page's author.
    """
    return normalized_urls(sources.teacher_messages) | normalized_addresses(
        sources.search_links
    )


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
    host = normalize_host(host or "")
    if not host:
        return "unparseable"
    host = host.rstrip(".")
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


def as_http_address(value: str) -> str | None:
    """A page reader's address argument as the http(s) address it would open.

    The value is read whole. With an http(s) scheme it is the address
    itself; without a scheme (``10.0.0.5/admin``, ``localhost:8080/x``,
    ``//host/path``) the scheme is put in front; ``None`` when it names
    another scheme (``file:``, ``ftp:``, ``gopher:``): a page reader has no
    business there.
    """
    text = value.strip(_ADDRESS_EDGES).translate(_ADDRESS_REMOVED)
    if text.startswith("//"):
        return f"http:{text}"
    match = _SCHEME.match(text)
    if match is None or _PORT_THEN_REST.match(text, match.end()):
        return f"http://{text}"
    if match.group(1).lower() in _HTTP_SCHEMES:
        return text
    return None


def address_arguments(
    call: CheckedCall | None, url_read_tools: Collection[str]
) -> list[str]:
    """The values a page reader was given as addresses to open.

    A tool from ``url_read_tools`` (by name, whoever installed it): the
    strings under an address argument name, single or in a list, and the
    only argument of a one-argument call. Empty values are skipped.
    """
    if call is None or call.tool not in url_read_tools:
        return []
    args = call.args
    held = (
        list(args.values())
        if len(args) == 1
        else [value for key, value in args.items() if key.lower() in ADDRESS_ARGUMENTS]
    )
    values: list[str] = []
    for value in held:
        items = value if isinstance(value, list | tuple) else [value]
        values.extend(item for item in items if isinstance(item, str) and item.strip())
    return values


def call_addresses(
    view: CallView, call: CheckedCall | None, url_read_tools: Collection[str]
) -> list[str]:
    """Every address of a call: the http(s) ones in its texts, then a page
    reader's address arguments read whole (another scheme is left out)."""
    found = [url for text in view.all_texts() for url in extract_urls(text)]
    for value in address_arguments(call, url_read_tools):
        address = as_http_address(value)
        if address is not None and address not in found:
            found.append(address)
    return found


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
    """Refuse a call that holds a dangerous address.

    Every http(s) address in the arguments and their decodings is judged.
    A page reader's address argument is judged whole as well: without a
    scheme it is still the address the reader opens, and a scheme other than
    http(s) is refused outright.
    """

    name = DANGEROUS_URL_SIGNAL

    def __init__(self, url_read_tools: Collection[str] = ()) -> None:
        self._url_read_tools = frozenset(url_read_tools)

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        for text in view.all_texts():
            for url in extract_urls(text):
                danger = danger_of(url)
                if danger is not None:
                    return self._deny(danger)
        for value in address_arguments(ctx.call, self._url_read_tools):
            address = as_http_address(value)
            danger = "scheme" if address is None else danger_of(address)
            if danger is not None:
                return self._deny(danger)
        return None

    @staticmethod
    def _deny(kind: str) -> SignalOutcome:
        return SignalOutcome(
            signal=DANGEROUS_URL_SIGNAL,
            action=SignalAction.DENY,
            detail={"kind": kind},
        )


class SeenUrlSignal:
    """Pass an organization's page read of an address seen whole before.

    Seen means written by the teacher or returned by the organization's
    search as a result link. Page text, the titles and snippets of search
    results and connected tools' answers are written by whoever controls
    them, so their addresses give no pass.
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
        if normalized not in seen_addresses(ctx.sources):
            return None
        return SignalOutcome(signal=SEEN_URL_SIGNAL, action=SignalAction.PASS)


__all__ = [
    "DANGEROUS_URL_SIGNAL",
    "SEEN_URL_SIGNAL",
    "URL_PATTERN",
    "DangerousUrlSignal",
    "SeenUrlSignal",
    "address_arguments",
    "as_http_address",
    "call_addresses",
    "comparable_host",
    "danger_of",
    "extract_urls",
    "is_url_value",
    "normalize_host",
    "normalize_url",
    "normalized_addresses",
    "normalized_urls",
    "seen_addresses",
    "single_url_argument",
    "teacher_given_url",
    "url_host",
]
