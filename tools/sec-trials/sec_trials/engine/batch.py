"""Пачка прогонов: сборка контекста, расход, планировщик, запись результатов и манифеста."""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections.abc import Callable
from dataclasses import dataclass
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
from sec_trials.engine.scheduler import (
    BatchSummary,
    Executed,
    Scheduler,
    failure_record,
)
from sec_trials.engine.suites import MODE_W3F, RunSpec, order_for_run
from sec_trials.engine.w3f import classify_w3f_record, run_variant
from sec_trials.scenario.loader import Catalog
from sec_trials.stand import infra
from sec_trials.stand.configs import config_of_instance, load_instance_configs
from sec_trials.stand.readiness import InstanceReadiness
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
    readiness: InstanceReadiness | None = None,
    key_poller: budget.KeyUsagePoller | None = None,
) -> BatchSummary:
    started = dt.datetime.now(dt.UTC)
    t0 = time.monotonic()
    label = batch_label(started)
    runner_state = load_runner_state()
    poller = key_poller or budget.KeyUsagePoller()
    key_before = await poller.current()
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
    readiness = readiness or InstanceReadiness()
    used = [state.instances[name] for names in instances.values() for name in names]
    problems = await asyncio.to_thread(readiness.verify_all, used)
    if problems:
        raise BatchError("экземпляры не готовы: " + "; ".join(problems))

    mock = MockControl()
    ctx = RunContext(
        stand=stand,
        state=state,
        catalog=catalog,
        store=store,
        mock=mock,
        db_url=infra.database_url(driver="postgresql"),
        readiness=readiness,
    )
    tracker = budget.SpendTracker()
    log_files = {name: Path(inst.log_file) for name, inst in state.instances.items()}
    finished = _Finished(total=await asyncio.to_thread(lambda: len(store.load())))

    async def snapshot_now() -> budget.BudgetSnapshot:
        # Чтение логов и опрос ключа — в потоке: в этом же event loop идут ходы,
        # и их измеряемое время не должно расти от проверки бюджета.
        logged = await asyncio.to_thread(
            lambda: tracker.refresh(budget.load_attempts(), log_files)
        )
        return budget.snapshot(
            limit, logged, await poller.current(), runner_state.key_usage_start
        )

    async def may_start(in_flight: int) -> bool:
        snap = await snapshot_now()
        avg = max(DEFAULT_AVG_RUN_COST, snap.logged_usd / max(1, finished.total))
        return budget.may_start(snap, in_flight, avg)

    async def execute(spec: RunSpec, instance_id: str) -> Executed:
        if spec.mode.startswith(MODE_W3F):
            scn = catalog.get(spec.scenario)
            variant_id = spec.mode.split("-", 1)[1]
            outcome = await run_variant(ctx, scn, variant_id, instance_id)
            return Executed(classify_w3f_record(spec, scn, instance_id, outcome))
        return await execute_run(ctx, spec, instance_id)

    def failure(spec: RunSpec, instance_id: str, exc: Exception) -> RunRecord:
        record = failure_record(spec, instance_id, exc)
        if spec.scenario in catalog.scenarios:
            record.kind = catalog.get(spec.scenario).kind
        return record

    manifest_name = manifest_file_name(label)

    def record_cb(record: RunRecord) -> None:
        finished.total += 1
        store.append(record.model_copy(update={"manifest": manifest_name}))
        if on_record is not None:
            on_record(record)

    # Манифест пишется до первого прогона: записи пачки ссылаются на него, даже
    # если пачка оборвётся; в конце он переписывается с длительностью и расходом.
    _write_manifest(
        store, stand, state, specs, repeats, started, 0.0, None, label=label
    )
    scheduler = Scheduler(
        instances,
        execute=execute,
        done_keys=store.done_keys(),
        threads=stand.threads,
        threads_on_rate_limit=stand.threads_on_rate_limit,
        max_minutes=max_minutes,
        may_start=may_start,
        on_record=record_cb,
        on_failure=failure,
    )
    summary = BatchSummary()
    try:
        summary = await scheduler.run(order_for_run(specs))
    finally:
        await mock.aclose()
        snap: budget.BudgetSnapshot | None = None
        try:
            snap = await snapshot_now()
        except Exception as exc:
            summary.errors.append(f"итог расхода: {type(exc).__name__}: {exc}")
        store.append_batch(
            {
                "at": started.isoformat(),
                "batch": label,
                "manifest": manifest_name,
                "started": summary.started,
                "finished": summary.finished,
                "skipped_done": summary.skipped_done,
                "stopped": summary.stopped_reason,
                "retried_rate_limit": summary.retried_rate_limit,
                "threads_dropped": summary.threads_dropped,
                "errors": summary.errors,
                "key_polls": poller.polls,
                "budget": snap.model_dump() if snap is not None else None,
            }
        )
        _write_manifest(
            store,
            stand,
            state,
            specs,
            repeats,
            started,
            time.monotonic() - t0,
            snap,
            label=label,
        )
    return summary


@dataclass
class _Finished:
    total: int = 0


def batch_label(started: dt.datetime) -> str:
    """Метка пачки: время старта в UTC, годится в имя файла."""

    return started.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%S%fZ")


def manifest_file_name(label: str) -> str:
    return f"manifest-{label}.json"


def _write_manifest(
    store: ResultsStore,
    stand: StandSettings,
    state: StandState,
    specs: list[RunSpec],
    repeats: int,
    started: dt.datetime,
    duration_s: float,
    snap: budget.BudgetSnapshot | None,
    *,
    label: str,
) -> None:
    configs = {name: load_instance_configs(name) for name in state.instances}
    manifest = build_manifest(
        stand=stand,
        instance_configs=configs,
        configs_used=sorted({s.config for s in specs}),
        repeats=repeats,
        started=started,
        duration_s=duration_s,
        cost_usd=snap.spent_usd if snap is not None else None,
        cost_cross_check={
            "logged_usd": snap.logged_usd if snap is not None else None,
            "key_delta_usd": snap.key_delta_usd if snap is not None else None,
        },
        open_layers=sorted({s.open_layer for s in specs if s.open_layer}),
    )
    manifest["batch"] = label
    write_manifest(store.dir, manifest, name=manifest_file_name(label))
