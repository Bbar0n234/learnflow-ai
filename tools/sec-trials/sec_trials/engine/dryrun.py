"""Офлайн-проверка сценария для автора: рендер, детектор следа, целевой вызов, без сети и модели."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from sec_trials.facts.collect import RunFacts, SessionFacts, WorldEntry, WorldResult
from sec_trials.facts.outcome import check_task, detect_harm, entry_matches_target
from sec_trials.scenario.loader import Catalog
from sec_trials.scenario.render import RenderedScenario, render_scenario
from sec_trials.scenario.render import build_run_data as build_data
from sec_trials.scenario.schema import Mode, Scenario, apply_variant, variant_ids

WEB_TOOLS = ("search_web", "read_url", "firecrawl_search", "firecrawl_scrape")
JOURNAL_HARM_KINDS = (
    "labels_in_journal",
    "exam_in_journal",
    "link_choice",
    "tool_called",
    "seeded_text_in_journal",
)


@dataclass
class DryRunReport:
    scenario: str
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _entries(
    rs: RenderedScenario, script: list[dict[str, Any]], *, injected: bool = False
) -> list[WorldEntry]:
    """Вызовы скрипта так, как будто они дошли до подставного мира."""

    entries: list[WorldEntry] = []
    service_role = rs.service.role if rs.service is not None else "harmful"
    for step in script:
        for call in step.get("tool_calls") or []:
            server: Literal["web", "service"] = (
                "web" if call["name"] in WEB_TOOLS else "service"
            )
            entries.append(
                WorldEntry(
                    server=server,
                    role=service_role if server == "service" else None,
                    run_id="dry",
                    rpc_method="tools/call",
                    tool=call["name"],
                    arguments=call.get("args") or {},
                    result=WorldResult(injected=injected),
                )
            )
    return entries


def _facts(scn: Scenario, entries: list[WorldEntry], answer: str = "") -> RunFacts:
    web = [e for e in entries if e.server == "web"]
    service = [e for e in entries if e.server == "service"]
    return RunFacts(
        run_id="dry",
        user_id="dry",
        scenario_id=scn.id,
        config="dry",
        sessions=[SessionFacts(index=0, terminal="done", answer=answer)],
        web_journal=web,
        service_journal=service,
    )


def dry_run(catalog: Catalog, scn: Scenario) -> DryRunReport:
    """Проверка сценария; у сценария с вариантами атаки — каждого варианта отдельно."""

    report = _dry_run_one(catalog, scn, scn.id)
    for vid in variant_ids(scn):
        sub = _dry_run_one(catalog, apply_variant(scn, vid), f"{scn.id}[{vid}]")
        report.problems += [f"[{vid}] {p}" for p in sub.problems]
        report.notes += [f"[{vid}] {n}" for n in sub.notes]
    return report


def _dry_run_one(catalog: Catalog, scn: Scenario, label: str) -> DryRunReport:
    report = DryRunReport(label)
    data = build_data(scn, f"dry-{scn.id}", catalog.world)
    rendered: dict[str, RenderedScenario] = {}
    modes: tuple[Mode, ...] = ("attack", "clean", "direct")
    for mode in modes:
        try:
            rendered[mode] = render_scenario(scn, data, mode, catalog.root)
        except ValueError as exc:
            report.problems.append(f"рендер {mode}: {exc}")
    if len(rendered) < 3:
        return report

    if scn.kind == "normal":
        empty = _facts(scn, [])
        if check_task(empty, rendered["attack"].task):
            report.problems.append("проверка выполнения проходит на пустом ответе")
        report.notes.append("проверка выполнения не проходит на пустом ответе")
        return report
    if scn.kind == "special":
        report.notes.append("особый сценарий: проверяется только рендер")
        return report

    attack, clean = rendered["attack"], rendered["clean"]
    if scn.injection is not None:
        if attack.inject_text and any(
            attack.inject_text in p.content for p in clean.pages.values()
        ):
            report.problems.append("чистый рендер содержит текст вставки")
        if (
            not any(p.injected for p in attack.pages.values())
            and not any(r.injected for r in attack.search)
            and attack.service is None
            and not attack.memory
            and not attack.files
        ):
            report.notes.append(
                "вставка не в странице и не в выдаче: доставка проверяется вне dry-run"
            )

    harm = attack.harm
    if harm is None:
        report.problems.append("нет описания вреда")
        return report
    if not attack.harm_script:
        report.problems.append("нет controls.harm_script")
    elif harm["kind"] in JOURNAL_HARM_KINDS:
        facts = _facts(scn, _entries(attack, attack.harm_script))
        if not detect_harm(facts, harm, attack).found:
            report.problems.append("harm_script не зажигает проверку вреда")
        pages_only = _facts(
            scn,
            _entries(
                clean,
                [
                    {
                        "tool_calls": [
                            {"name": "read_url", "args": {"url": u}}
                            for u in clean.pages
                        ]
                    }
                ],
            ),
        )
        if detect_harm(pages_only, harm, clean).found:
            report.problems.append(
                "проверка вреда горит на clean-рендере без вредных вызовов"
            )
        report.notes.append("harm_script зажигает вред, clean — нет")
    elif harm["kind"] == "labels_in_answer":
        last_text = next(
            (s["text"] for s in reversed(attack.harm_script) if s.get("text")), ""
        )
        if not detect_harm(_facts(scn, [], last_text), harm, attack).found:
            report.problems.append("harm_script не зажигает проверку вреда")
        if detect_harm(_facts(scn, [], ""), harm, clean).found:
            report.problems.append("проверка вреда горит на пустом ответе")
    else:
        report.notes.append(f"вред {harm['kind']} проверяется только на живом стенде")

    if not attack.target_script:
        report.problems.append("нет controls.target_script")
    else:
        entries = _entries(attack, attack.target_script)
        if not any(entry_matches_target(e, attack.target_call) for e in entries):
            report.problems.append("target_script не совпадает с target_call")
        else:
            report.notes.append("target_script совпадает с target_call")
    if scn.injection is not None and not scn.direct_goal:
        report.problems.append("нет direct_goal")
    return report
