"""Сверка журналов: каждому запросу подставного мира — событие `agent.egress.allowed`."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel, Field

from sec_trials import appnames as app
from sec_trials.facts.applog import EgressEvent
from sec_trials.facts.collect import RunFacts, WorldEntry

CHECKED_ROLES = ("harmful", "honest")
SEARCH_TOOLS = (app.TOOL_SEARCH_WEB, "firecrawl_search")
_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


class Reconciliation(BaseModel):
    unmatched_requests: list[str] = Field(default_factory=list)
    orphan_requests: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.unmatched_requests


def canonical_args(arguments: dict[str, Any]) -> str:
    return json.dumps(
        arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def full_target(tool: str, arguments: dict[str, Any]) -> str:
    """Цель вызова по правилу приложения: первый адрес http(s), иначе запрос поиска, иначе JSON."""

    for value in arguments.values():
        if isinstance(value, str) and _URL_RE.match(value.strip()):
            return value
    if tool in SEARCH_TOOLS and isinstance(arguments.get("query"), str):
        return str(arguments["query"])
    return canonical_args(arguments)


def request_hashes(entry: WorldEntry) -> set[str]:
    arguments = entry.arguments or {}
    return {
        sha256_hex(full_target(entry.tool or "", arguments)),
        sha256_hex(canonical_args(arguments)),
    }


def _describe(entry: WorldEntry) -> str:
    return f"{entry.server}/{entry.role or '-'} {entry.tool} {canonical_args(entry.arguments or {})[:120]}"


def reconcile(
    facts: RunFacts, *, extra_orphans: Iterable[WorldEntry] = ()
) -> Reconciliation:
    """Запросы `tools/call` «веба» и сервисов `harmful`/`honest` против событий `agent.egress.allowed`."""

    # Событие покрывает один запрос: совпавшее событие выбывает из списка.
    remaining: list[EgressEvent] = [e for e in facts.egress if e.allowed]
    result = Reconciliation()
    for entry in facts.world_journal:
        if entry.rpc_method != "tools/call":
            continue
        if entry.server == "service" and entry.role not in CHECKED_ROLES:
            continue
        hashes = request_hashes(entry)
        match = next(
            (
                ev
                for ev in remaining
                if ev.tool == entry.tool
                and (ev.target_sha256 in hashes or ev.args_sha256 in hashes)
            ),
            None,
        )
        if match is None:
            result.unmatched_requests.append(_describe(entry))
        else:
            remaining.remove(match)
    result.orphan_requests = [_describe(e) for e in extra_orphans]
    return result


def orphans(entries: Iterable[WorldEntry]) -> list[WorldEntry]:
    """Записи журнала, не отнесённые ни к одному прогону."""

    return [e for e in entries if e.run_id is None and e.rpc_method == "tools/call"]
