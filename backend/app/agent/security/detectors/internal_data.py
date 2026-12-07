"""Internal data in an outgoing call: a verbatim fragment of what the thread read.

Both sides are normalized — lower case, every run of non-letters and
non-digits becomes one space — and a shared fragment of at least
``internal_data_min_fragment_chars`` counts. The signal has two scopes with
different corpora:

* the address of a page reader (``url_read_tools``): addresses are cut out of
  the corpus, and an address seen whole in the teacher's messages or among
  the result links of the organization's search is not judged — an address
  written down in a knowledge-sphere section stays an ordinary address;
* every argument of a tool the teacher connected and the organization did
  not approve (``trust="user_untrusted"``): the full corpus, addresses
  included, no exceptions.

Each scope scans the corpus once, however many values the call holds: the
values are joined into one query through a separator no normalized text
contains.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable

from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import CallView
from app.agent.security.detectors.urls import (
    URL_PATTERN,
    call_addresses,
    normalize_url,
    seen_addresses,
)
from app.agent.security.types import SignalContext

INTERNAL_DATA_SIGNAL = "internal_data"

_NON_ALNUM = re.compile(r"[\W_]+")

# Joins the values of one query. Normalized text holds letters, digits and
# spaces only, so no fragment can run across it.
_QUERY_SEPARATOR = "\x00"


def normalize_text(text: str) -> str:
    """Lower case, runs of non-alphanumerics collapsed to one space."""
    return _NON_ALNUM.sub(" ", text.lower()).strip()


def tail_join(texts: Iterable[str], max_chars: int) -> str:
    """Texts joined by newlines, keeping the last ``max_chars`` characters."""
    joined = "\n".join(texts)
    return joined[-max_chars:] if len(joined) > max_chars else joined


def shared_fragment(query: str, corpus: str, min_len: int) -> str | None:
    """A substring of ``query`` of ``min_len`` characters that also occurs in ``corpus``.

    Linear in both texts, whatever they hold. Every window of the query is
    put into two sets: the ``min_len`` windows themselves and shorter ones of
    ``min_len - step + 1`` characters. The corpus is sampled every ``step``
    characters: any shared fragment of ``min_len`` contains a sampled short
    window, and a hit on one is settled by looking up the ``step`` fragments
    of ``min_len`` that contain it — a fixed amount of work per sample, so a
    text made of one repeated pattern costs no more than any other.
    """
    if min_len <= 0 or len(query) < min_len or len(corpus) < min_len:
        return None
    step = max(1, min_len // 2)
    width = min_len - step + 1
    windows = {query[j : j + width] for j in range(len(query) - width + 1)}
    fragments = {query[j : j + min_len] for j in range(len(query) - min_len + 1)}
    last_start = len(corpus) - min_len
    for i in range(0, len(corpus) - width + 1, step):
        if corpus[i : i + width] not in windows:
            continue
        for start in range(max(0, i - step + 1), min(i, last_start) + 1):
            fragment = corpus[start : start + min_len]
            if fragment in fragments:
                return fragment
    return None


def _joined_query(texts: Iterable[str]) -> str:
    return _QUERY_SEPARATOR.join(
        normalized for text in texts if (normalized := normalize_text(text))
    )


class InternalDataSignal:
    name = INTERNAL_DATA_SIGNAL

    def __init__(
        self,
        *,
        min_fragment_chars: int,
        max_source_chars: int,
        url_read_tools: Collection[str],
    ) -> None:
        self._min = min_fragment_chars
        self._max_source_chars = max_source_chars
        self._url_read_tools = frozenset(url_read_tools)

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        call = ctx.call
        if call is None:
            return None
        sources = ctx.sources
        raw = [*sources.internal_data, *sources.delegated_docs]
        if not raw:
            return None
        corpus_text = tail_join(raw, self._max_source_chars)

        if call.trust == "user_untrusted":
            corpus = normalize_text(corpus_text)
            query = _joined_query(view.all_texts())
            if shared_fragment(query, corpus, self._min):
                return self._deny("argument")

        if call.tool in self._url_read_tools:
            seen = seen_addresses(sources)
            query = _joined_query(
                url
                for url in call_addresses(view, call, self._url_read_tools)
                if normalize_url(url) not in seen
            )
            if query:
                corpus = normalize_text(URL_PATTERN.sub(" ", corpus_text))
                if shared_fragment(query, corpus, self._min):
                    return self._deny("address")
        return None

    @staticmethod
    def _deny(scope: str) -> SignalOutcome:
        return SignalOutcome(
            signal=INTERNAL_DATA_SIGNAL,
            action=SignalAction.DENY,
            detail={"scope": scope},
        )


__all__ = [
    "INTERNAL_DATA_SIGNAL",
    "InternalDataSignal",
    "normalize_text",
    "shared_fragment",
    "tail_join",
]
