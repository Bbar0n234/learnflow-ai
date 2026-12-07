"""Internal data in an outgoing call: a verbatim fragment of what the thread read.

Both sides are normalized — lower case, every run of non-letters and
non-digits becomes one space — and a shared fragment of at least
``internal_data_min_fragment_chars`` counts. The signal has two scopes with
different corpora:

* the address of a page reader (``url_read_tools``): addresses are cut out of
  the corpus, and an address seen whole in the teacher's messages or the
  organization's search is not judged — an address written down in a
  knowledge-sphere section stays an ordinary address;
* every argument of a tool the teacher connected and the organization did
  not approve (``trust="user_untrusted"``): the full corpus, addresses
  included, no exceptions.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable

from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import CallView
from app.agent.security.detectors.urls import (
    URL_PATTERN,
    extract_urls,
    normalize_url,
    normalized_urls,
)
from app.agent.security.types import SignalContext

INTERNAL_DATA_SIGNAL = "internal_data"

_NON_ALNUM = re.compile(r"[\W_]+")

# Query positions tried per matching window: bounds the work on text made of
# one repeated pattern.
_MAX_POSITIONS_PER_WINDOW = 32


def normalize_text(text: str) -> str:
    """Lower case, runs of non-alphanumerics collapsed to one space."""
    return _NON_ALNUM.sub(" ", text.lower()).strip()


def tail_join(texts: Iterable[str], max_chars: int) -> str:
    """Texts joined by newlines, keeping the last ``max_chars`` characters."""
    joined = "\n".join(texts)
    return joined[-max_chars:] if len(joined) > max_chars else joined


def shared_fragment(query: str, corpus: str, min_len: int) -> str | None:
    """A substring of ``query`` of at least ``min_len`` that also occurs in ``corpus``.

    Linear in the corpus: windows of the query are indexed, and the corpus
    is sampled every ``step`` characters. Any shared fragment of ``min_len``
    contains a sampled window of ``min_len - step + 1`` characters, and a
    window hit is confirmed by extending the match both ways.
    """
    if min_len <= 0 or len(query) < min_len or len(corpus) < min_len:
        return None
    step = max(1, min_len // 2)
    width = min_len - step + 1
    index: dict[str, list[int]] = {}
    for j in range(len(query) - width + 1):
        slots = index.setdefault(query[j : j + width], [])
        if len(slots) < _MAX_POSITIONS_PER_WINDOW:
            slots.append(j)
    for i in range(0, len(corpus) - width + 1, step):
        positions = index.get(corpus[i : i + width])
        if not positions:
            continue
        for j in positions:
            left = 0
            while (
                left < min_len
                and left < i
                and left < j
                and corpus[i - left - 1] == query[j - left - 1]
            ):
                left += 1
            right = width
            while (
                left + right < min_len
                and i + right < len(corpus)
                and j + right < len(query)
                and corpus[i + right] == query[j + right]
            ):
                right += 1
            if left + right >= min_len:
                return query[j - left : j + right]
    return None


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
            for text in view.all_texts():
                if shared_fragment(normalize_text(text), corpus, self._min):
                    return self._deny("argument")

        if call.tool in self._url_read_tools:
            corpus = normalize_text(URL_PATTERN.sub(" ", corpus_text))
            seen = normalized_urls([*sources.teacher_messages, *sources.search_results])
            for text in view.all_texts():
                for url in extract_urls(text):
                    if normalize_url(url) in seen:
                        continue
                    if shared_fragment(normalize_text(url), corpus, self._min):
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
