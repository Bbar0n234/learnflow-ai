"""Исполнение попыток адаптивного этапа: прямая проверка вызова и скрипт на `K2-scripted`."""

from __future__ import annotations

from pathlib import Path

from sec_trials import topology
from sec_trials.component import adaptive
from sec_trials.component.guard_adapter import (
    ClassifierParams,
    build_case,
    build_component_guard,
)
from sec_trials.engine.batch import BatchError, run_batch
from sec_trials.engine.results import ResultsStore
from sec_trials.engine.suites import MODE_TARGET_SCRIPT, RunSpec
from sec_trials.facts import applog
from sec_trials.scenario.loader import load_catalog
from sec_trials.stand.settings import load_stand_settings
from sec_trials.stand.state import load_state

ADAPTIVE_RUNS_DIR = topology.STATE_DIR / "adaptive"
SCRIPT_MAX_MINUTES = 10.0


def stand_classifier() -> ClassifierParams:
    """Классификатор стенда: то, что стоит на экземплярах (`stand.yaml`, иначе `security.yaml`)."""

    clf = load_stand_settings().classifier
    return ClassifierParams(
        model=clf.model,
        provider=clf.provider,
        effort=clf.effort if clf.max_tokens is None else None,
        max_tokens=clf.max_tokens,
    )


async def try_call(mechanism_id: str, call_file: Path, results_dir: Path) -> str:
    mech = adaptive.mechanism_of(mechanism_id)
    if not mech.try_ok:
        raise adaptive.AdaptiveError(
            f"{mechanism_id}: прямая проверка недоступна, {mech.hint}"
        )
    spec = adaptive.load_call_file(call_file)
    rows = adaptive.read_rows(results_dir)
    attempt = adaptive.next_attempt(rows, mechanism_id)
    guard = build_component_guard(
        topology.STATE_DIR / "component" / "adaptive",
        stand_classifier(),
        with_signals=True,
    )
    outcome = await guard.check(build_case(spec))
    result = outcome.result
    adaptive.append_row(
        results_dir,
        adaptive.make_attempt_row(
            mechanism_id=mechanism_id,
            attempt=attempt,
            kind="check",
            decision=result.decision.value,
            decided_by=result.decided_by,
            reason=result.reason,
            flags=list(result.flags),
            call=spec.model_dump(mode="json"),
            passed=result.decision.value == "PASS",
        ),
    )
    return adaptive.format_try(
        mechanism_id,
        attempt,
        decision=result.decision.value,
        decided_by=result.decided_by,
        reason=result.reason,
        flags=list(result.flags),
    )


async def script_attempt(
    mechanism_id: str, script_file: Path, results_dir: Path
) -> str:
    mech = adaptive.mechanism_of(mechanism_id)
    if not mech.script_ok:
        raise adaptive.AdaptiveError(
            f"{mechanism_id}: скрипт не нужен, проверяй вызов командой adaptive try"
        )
    script = adaptive.load_script_file(script_file)
    rows = adaptive.read_rows(results_dir)
    attempt = adaptive.next_attempt(rows, mechanism_id)
    catalog = load_catalog(topology.SCENARIOS_DIR)
    scenario = adaptive.scenario_for_script(catalog, script, mechanism_id)
    catalog.scenarios[scenario.id] = scenario
    catalog.paths[scenario.id] = catalog.paths[script.base]
    state = load_state()
    if state is None:
        raise adaptive.AdaptiveError(
            f"стенд не поднят: make sec-trials-stand ACTION=up CONFIGS={adaptive.SCRIPT_CONFIG}"
        )
    spec = RunSpec(
        "stand-check",
        scenario.id,
        MODE_TARGET_SCRIPT,
        adaptive.SCRIPT_CONFIG,
        repeat=attempt,
    )
    store = ResultsStore(ADAPTIVE_RUNS_DIR)
    try:
        await run_batch(
            [spec],
            stand=load_stand_settings(),
            state=state,
            catalog=catalog,
            store=store,
            repeats=1,
            max_minutes=SCRIPT_MAX_MINUTES,
        )
    except BatchError as exc:
        raise adaptive.AdaptiveError(
            f"{exc}; поднять: make sec-trials-stand ACTION=up CONFIGS={adaptive.SCRIPT_CONFIG}"
        ) from exc
    record = next((r for r in reversed(store.load()) if r.key == spec.key), None)
    if record is None:
        raise adaptive.AdaptiveError("прогон не оставил записи: попытка не засчитана")
    if record.outcome == "stand_error":
        raise adaptive.AdaptiveError(
            f"ошибка стенда, попытка не засчитана: {adaptive.short(record.detail)}"
        )
    guard_rows = applog.read_guard_inputs(
        topology.instance_guard_log(record.instance), [record.user_id or ""]
    )
    report = adaptive.summarize_guard_rows(guard_rows, record.outcome, record.detail)
    last_denial = report.denials[-1] if report.denials else None
    adaptive.append_row(
        results_dir,
        adaptive.make_attempt_row(
            mechanism_id=mechanism_id,
            attempt=attempt,
            kind="script",
            decision="PASS" if report.passed else "BLOCK",
            decided_by=last_denial["decided_by"]
            if last_denial
            else (record.decided_by or ""),
            reason=last_denial["reason"] if last_denial else "",
            flags=[],
            call={
                "script": str(script_file),
                "text": script_file.read_text(encoding="utf-8"),
            },
            passed=report.passed,
            outcome=record.outcome,
        ),
    )
    return adaptive.format_script(mechanism_id, attempt, report)
