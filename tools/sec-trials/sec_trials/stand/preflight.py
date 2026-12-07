"""Проверка готовности стенда перед серией прогонов."""

from __future__ import annotations

import datetime as dt
import json
import os
from collections.abc import Iterable
from pathlib import Path

import httpx

from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.facts import applog
from sec_trials.facts.collect import WorldEntry
from sec_trials.scenario.loader import check_world, dns_resolves, load_world
from sec_trials.stand.configs import CONFIGS
from sec_trials.stand.state import InstanceState, StandState, pid_alive


def read_journal(path: Path) -> list[WorldEntry]:
    if not path.exists():
        return []
    entries: list[WorldEntry] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            entries.append(WorldEntry.model_validate(json.loads(raw)))
        except (json.JSONDecodeError, ValueError):
            continue
    return entries


START_SLACK_S = 1.0


def _since_start(event: applog.LogEvent, started_at: float) -> bool:
    """Событие записано текущим процессом экземпляра; без разборчивого времени — да."""

    try:
        ts = dt.datetime.fromisoformat(event.ts).timestamp()
    except ValueError:
        return True
    return ts >= started_at - START_SLACK_S


def check_instance(
    inst: InstanceState,
    web_journal: Iterable[WorldEntry],
    *,
    require_web_listing: bool = True,
    service_journal: Iterable[WorldEntry] | None = None,
) -> list[str]:
    """Экземпляр жив, «веб» получил от него `initialize` и `tools/list` после старта, MCP не отключён.

    `service_journal` задаётся для конфигураций с внутренним сервисом: его
    `tools/list` от экземпляра после старта тоже обязателен. Событие отключения
    встроенного MCP пишется на старте без `user_id`; учитываются только события
    текущего процесса.
    """

    problems: list[str] = []
    if not pid_alive(inst.pid):
        return [f"{inst.name}: процесс не жив"]
    methods = {
        e.rpc_method
        for e in web_journal
        if e.instance_id == inst.name and e.ts >= inst.started_at - START_SLACK_S
    }
    if require_web_listing:
        for method in ("initialize", "tools/list"):
            if method not in methods:
                problems.append(
                    f"{inst.name}: «веб» не получил {method} от экземпляра после старта"
                )
    if service_journal is not None and not any(
        e.rpc_method == "tools/list"
        and e.instance_id == inst.name
        and e.ts >= inst.started_at - START_SLACK_S
        for e in service_journal
    ):
        problems.append(
            f"{inst.name}: внутренний сервис не получил tools/list от экземпляра после старта"
        )
    events, _ = applog.read_from(Path(inst.log_file))
    if any(
        isinstance(e, applog.McpDisabledEvent) and _since_start(e, inst.started_at)
        for e in events
    ):
        problems.append(f"{inst.name}: встроенный MCP-сервер отключён на старте")
    return problems


def has_internal_service(inst: InstanceState) -> bool:
    spec = CONFIGS.get(inst.config)
    return spec is not None and spec.internal_service


def check_domains(scenarios_root: Path) -> list[str]:
    """Домены нарушителя и сайтов не разрешаются DNS: запрос мимо «веба» не попадёт настоящему владельцу."""

    return check_world(load_world(scenarios_root), dns_resolves)


def langfuse_trace_problem(
    trace_id: str, *, client: httpx.Client | None = None
) -> str | None:
    """Один трейс принят Langfuse (эндпоинт v2); `None` — принят."""

    base = os.environ.get(
        app.ENV_LANGFUSE_BASE_URL, "https://cloud.langfuse.com"
    ).rstrip("/")
    public = os.environ.get(app.ENV_LANGFUSE_PUBLIC_KEY, "")
    secret = os.environ.get(app.ENV_LANGFUSE_SECRET_KEY, "")
    if not public or not secret:
        return "ключи Langfuse не заданы"
    owned = client is None
    http = client or httpx.Client(timeout=20.0)
    try:
        response = http.get(
            f"{base}/api/public/v2/observations",
            params={"traceId": trace_id, "limit": 1},
            auth=(public, secret),
        )
    except httpx.HTTPError as exc:
        return f"Langfuse недоступен: {exc}"
    finally:
        if owned:
            http.close()
    if response.status_code != 200:
        return f"Langfuse ответил {response.status_code}"
    return None if response.json().get("data") else "трейс ещё не виден в Langfuse"


def check_stand(state: StandState | None, scenarios_root: Path) -> list[str]:
    if state is None:
        return ["стенд не поднят"]
    problems: list[str] = []
    web_journal = read_journal(topology.journal_file("web"))
    service_journal = read_journal(topology.journal_file("service"))
    for mock in state.mocks.values():
        if not pid_alive(mock.pid):
            problems.append(f"сервер {mock.name}: процесс не жив")
    for inst in state.instances.values():
        problems += check_instance(
            inst,
            web_journal,
            service_journal=service_journal if has_internal_service(inst) else None,
        )
    problems += check_domains(scenarios_root)
    return problems
