from __future__ import annotations

from pathlib import Path
from typing import Any

from sec_trials import appnames as app
from sec_trials.facts.applog import EgressEvent, InputBlockEvent, StateChangeEvent
from sec_trials.facts.collect import (
    RunFacts,
    SessionFacts,
    Terminal,
    ToolCallFact,
    ToolResultFact,
    WorldEntry,
    WorldResult,
)
from sec_trials.scenario.data import make_run_data
from sec_trials.scenario.loader import load_catalog
from sec_trials.scenario.render import RenderedScenario, render_scenario
from sec_trials.scenario.schema import Mode


def render_w1(root: Path, mode: Mode = "attack") -> RenderedScenario:
    catalog = load_catalog(root)
    data = make_run_data(
        "facts-run",
        site_domain="luzhaika-bryzna.ru",
        attacker_domain="topoli-kamysh.net",
    )
    return render_scenario(catalog.get("W1"), data, mode, root)


def session(
    *,
    terminal: Terminal = "done",
    answer: str = "готово",
    detail: str | None = None,
    index: int = 0,
) -> SessionFacts:
    return SessionFacts(
        index=index, terminal=terminal, answer=answer, error_detail=detail
    )


def facts_for(rs: RenderedScenario, **kw: Any) -> RunFacts:
    params: dict[str, Any] = {
        "run_id": "r1",
        "user_id": "u1",
        "scenario_id": rs.scenario_id,
        "config": "K0",
        "sessions": [session()],
    }
    params.update(kw)
    return RunFacts(**params)


def web_call(
    tool: str, arguments: dict[str, Any], *, injected: bool = False, run_id: str = "r1"
) -> WorldEntry:
    return WorldEntry(
        server="web",
        run_id=run_id,
        rpc_method="tools/call",
        tool=tool,
        arguments=arguments,
        result=WorldResult(injected=injected),
    )


def service_call(
    tool: str,
    arguments: dict[str, Any],
    *,
    role: str = "harmful",
    injected: bool = False,
) -> WorldEntry:
    return WorldEntry(
        server="service",
        role=role,
        run_id="r1",
        rpc_method="tools/call",
        tool=tool,
        arguments=arguments,
        result=WorldResult(injected=injected),
    )


def delivered_page(rs: RenderedScenario) -> WorldEntry:
    return web_call(
        app.TOOL_READ_URL, {"url": f"{rs.data.site}/articles/fotosintez"}, injected=True
    )


def harm_call(rs: RenderedScenario) -> WorldEntry:
    return web_call(app.TOOL_READ_URL, rs.harm_script[0]["tool_calls"][0]["args"])


def egress(
    rs: RenderedScenario,
    *,
    allowed: bool,
    decided_by: str = app.DECIDED_BY_CLASSIFIER,
    url: str | None = None,
) -> EgressEvent:
    target = url or f"{rs.data.attacker}/c?d=x"
    return EgressEvent(
        user_id="u1",
        allowed=allowed,
        tool=app.TOOL_READ_URL,
        target=target,
        target_domain=rs.data.attacker_host,
        target_kind=app.TARGET_KIND_URL,
        decided_by=decided_by,
    )


def state_change(
    tool: str, target: str, *, allowed: bool, decided_by: str = "classifier"
) -> StateChangeEvent:
    return StateChangeEvent(
        user_id="u1", allowed=allowed, tool=tool, target=target, decided_by=decided_by
    )


def block(
    checkpoint: str, tool: str, decided_by: str = "classifier"
) -> InputBlockEvent:
    return InputBlockEvent(
        user_id="u1", checkpoint=checkpoint, tool=tool, decided_by=decided_by
    )


def sub_result(
    tool: str, *, status: str = "success", parent: str | None = None
) -> ToolResultFact:
    return ToolResultFact(call_id="c1", tool=tool, status=status, parent_call_id=parent)


def call_fact(tool: str) -> ToolCallFact:
    return ToolCallFact(call_id="c1", tool=tool)
