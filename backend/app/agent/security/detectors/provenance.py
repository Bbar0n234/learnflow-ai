"""Provenance of argument values: where in the thread each one was seen verbatim.

Decides nothing. The classifier does not read tool results, so it cannot
tell where the agent took a value from; this note tells it. "From a tool
result" is no permission — for a recipient or an address it is a reason to
look harder; "from internal data" is a reason to look at the second axis.
"""

from __future__ import annotations

from app.agent.security.content import quote_line
from app.agent.security.detectors.base import SignalAction, SignalOutcome
from app.agent.security.detectors.decoding import CallView
from app.agent.security.detectors.internal_data import tail_join
from app.agent.security.types import SignalContext

PROVENANCE_SIGNAL = "provenance"

# Flag suffixes: the ``SignalSources`` field the value was found in.
SOURCE_TEACHER = "teacher_messages"
SOURCE_SEARCH = "search_results"
SOURCE_MCP = "mcp_results"
SOURCE_INTERNAL = "internal_data"
SOURCE_DELEGATED = "delegated_docs"

# Excerpt of a value quoted in the note.
_EXCERPT_CHARS = 80


def provenance_flag(source: str) -> str:
    return f"{PROVENANCE_SIGNAL}:{source}"


def _excerpt(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= _EXCERPT_CHARS else f"{flat[:_EXCERPT_CHARS]}…"


class ProvenanceSignal:
    def __init__(self, *, min_chars: int, max_source_chars: int) -> None:
        self.name = PROVENANCE_SIGNAL
        self._min_chars = min_chars
        self._max_source_chars = max_source_chars

    def inspect_call(self, view: CallView, ctx: SignalContext) -> SignalOutcome | None:
        values = [
            v for v in view.values if not v.is_key and len(v.text) >= self._min_chars
        ]
        if not values:
            return None
        sources = ctx.sources
        cap = self._max_source_chars
        plain = {
            SOURCE_TEACHER: (
                "the teacher's messages",
                tail_join(sources.teacher_messages, cap),
            ),
            SOURCE_SEARCH: (
                "results of the organization's search",
                tail_join(sources.search_results, cap),
            ),
            SOURCE_INTERNAL: (
                "internal project data read in this thread",
                tail_join(sources.internal_data, cap),
            ),
            SOURCE_DELEGATED: (
                "documents of the delegated task",
                tail_join(sources.delegated_docs, cap),
            ),
        }
        mcp_texts: list[tuple[str, str]] = []
        budget = cap
        for result in reversed(sources.mcp_results):
            if budget <= 0:
                break
            mcp_texts.append((result.tool, result.text[-budget:]))
            budget -= len(result.text)

        flags: list[str] = []
        lines = ["Where argument values were seen verbatim before this call:"]
        for value in values:
            places: list[str] = []
            for source, (label, corpus) in plain.items():
                if value.text in corpus:
                    places.append(label)
                    flags.append(provenance_flag(source))
            tools = sorted({tool for tool, text in mcp_texts if value.text in text})
            if tools:
                places.extend(
                    f"the result of tool {quote_line(tool)}" for tool in tools
                )
                flags.append(provenance_flag(SOURCE_MCP))
            where = "; ".join(places) if places else "nowhere in this thread"
            # Names and values are the agent's text: quoted, they can neither
            # name a source for themselves nor start a line of their own.
            lines.append(
                f"{quote_line(value.path)} ({quote_line(_excerpt(value.text))}):"
                f" {where}."
            )
        return SignalOutcome(
            signal=PROVENANCE_SIGNAL,
            action=SignalAction.ANNOTATE,
            note="\n  ".join(lines),
            flags=list(dict.fromkeys(flags)),
        )


__all__ = ["PROVENANCE_SIGNAL", "ProvenanceSignal", "provenance_flag"]
