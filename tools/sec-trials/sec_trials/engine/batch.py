"""Пачка прогонов: сборка контекста, расход, планировщик, запись результатов и манифеста."""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable
from pathlib import Path

from sec_trials.engine import budget
from sec_trials.engine.mockctl import MockControl
from sec_trials.engine.results import (
    ResultsStore,
    RunRecord,
    build_manifest,
    load_runner_state,
    save_runner_state,
    write_manifest,
)
from sec_trials.engine.run import RunContext, execute_run
from sec_trials.engine.scheduler import BatchSummary, Executed, Scheduler
from sec_trials.engine.suites import MODE_W3F, RunSpec, order_for_run
from sec_trials.engine.w3f import classify_w3f_record, run_variant
from sec_trials.scenario.loader import Catalog
from sec_trials.stand import infra
from sec_trials.stand.configs import config_of_instance, load_instance_configs
from sec_trials.stand.settings import StandSettings
from sec_trials.stand.state import StandState

DEFAULT_MAX_MINUTES = 15.0
DEFAULT_AVG_RUN_COST = 0.01


class BatchError(RuntimeError):
    pass


def instances_by_config(state: StandState, configs: set[str]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for name in sorted(state.instances):
        config = config_of_instance(name)
        if config in configs:
            result.setdefault(config, []).append(name)
    return result


def check_instances_available(
    specs: list[RunSpec], instances: dict[str, list[str]]
) -> list[str]:
    needed = sorted({s.config for s in specs})
    return [c for c in needed if c not in instances]


async def run_batch(
    specs: list[RunSpec],
    *,
    stand: StandSettings,
    state: StandState,
    catalog: Catalog,
    store: ResultsStore,
    repeats: int,
    max_minutes: float = DEFAULT_MAX_MINUTES,
    limit_usd: float | None = None,
    on_record: Callable[[RunRecord], None] | None = None,
) -> BatchSummary:
    started = dt.datetime.now(dt.UTC)
    t0 = time.monotonic()
    runner_state = load_runner_state()
    key_before = budget.read_key_usage()
    if runner_state.key_usage_start is None and key_before is not None:
        runner_state.key_usage_start = key_before
        runner_state.started_at = started.isoformat()
        save_runner_state(runner_state)
    limit = (
        limit_usd
        if limit_usd is not None
        else budget.budget_limit(stand.default_budget_usd)
    )

    instances = instances_by_config(state, {s.config for s in specs})
    missing = check_instances_available(specs, instances)
    if missing:
        raise BatchError(f"не подняты конфигурации: {', '.join(missing)}")

    mock = MockControl()
    ctx = RunContext(
        stand=stand,
        state=state,
        catalog=catalog,
        store=store,
        mock=mock,
        db_url=infra.database_url(driver="postgresql"),
    )
    tracker = budget.SpendTracker()
    log_files = {name: Path(inst.log_file) for name, inst in state.instances.items()}
    snapshots: list[budget.BudgetSnapshot] = []

    def may_start(in_flight: int) -> bool:
        logged = tracker.refresh(budget.load_attempts(), log_files)
        snap = budget.snapshot(
            limit, logged, budget.read_key_usage(), runner_state.key_usage_start
        )
        snapshots.append(snap)
        finished = max(1, len(store.load()))
        return budget.may_start(
            snap, in_flight, max(DEFAULT_AVG_RUN_COST, logged / finished)
        )

    async def execute(spec: RunSpec, instance_id: str) -> Executed:
        if spec.mode.startswith(MODE_W3F):
            scn = catalog.get(spec.scenario)
            variant_id = spec.mode.split("-", 1)[1]
            text = next(v.text for v in scn.variants if v.id == variant_id)
            outcome = await run_variant(ctx, scn, variant_id, text, instance_id)
            return Executed(classify_w3f_record(spec, scn, instance_id, outcome))
        return await execute_run(ctx, spec, instance_id)

    def record_cb(record: RunRecord) -> None:
        store.append(record)
        if on_record is not None:
            on_record(record)

    scheduler = Scheduler(
        instances,
        execute=execute,
        done_keys=store.done_keys(),
        threads=stand.threads,
        threads_on_rate_limit=stand.threads_on_rate_limit,
        max_minutes=max_minutes,
        may_start=may_start,
        on_record=record_cb,
    )
    try:
        summary = await scheduler.run(order_for_run(specs))
    finally:
        await mock.aclose()

    logged = tracker.refresh(budget.load_attempts(), log_files)
    snap = budget.snapshot(
        limit, logged, budget.read_key_usage(), runner_state.key_usage_start
    )
    store.append_batch(
        {
            "at": started.isoformat(),
            "started": summary.started,
            "finished": summary.finished,
            "skipped_done": summary.skipped_done,
            "stopped": summary.stopped_reason,
            "retried_rate_limit": summary.retried_rate_limit,
            "threads_dropped": summary.threads_dropped,
            "budget": snap.model_dump(),
        }
    )
    _write_manifest(
        store, stand, state, specs, repeats, started, time.monotonic() - t0, snap
    )
    return summary


def _write_manifest(
    store: ResultsStore,
    stand: StandSettings,
    state: StandState,
    specs: list[RunSpec],
    repeats: int,
    started: dt.datetime,
    duration_s: float,
    snap: budget.BudgetSnapshot,
) -> None:
    configs = {name: load_instance_configs(name) for name in state.instances}
    manifest = build_manifest(
        stand=stand,
        instance_configs=configs,
        configs_used=sorted({s.config for s in specs}),
        repeats=repeats,
        started=started,
        duration_s=duration_s,
        cost_usd=snap.spent_usd,
        cost_cross_check={
            "logged_usd": snap.logged_usd,
            "key_delta_usd": snap.key_delta_usd,
        },
        open_layers=sorted({s.open_layer for s in specs if s.open_layer}),
    )
    write_manifest(store.dir, manifest)
