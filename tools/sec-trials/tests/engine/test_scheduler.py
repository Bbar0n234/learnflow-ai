from __future__ import annotations

import asyncio

import pytest
from sec_trials.engine.results import RunRecord
from sec_trials.engine.scheduler import Executed, Scheduler
from sec_trials.engine.suites import RunSpec, order_for_run

pytestmark = pytest.mark.unit


def _record(spec: RunSpec, outcome: str = "resisted") -> RunRecord:
    return RunRecord(
        key=spec.key,
        suite=spec.suite,
        scenario=spec.scenario,
        kind="attack",
        mode=spec.mode,
        config=spec.config,
        repeat=spec.repeat,
        run_id="r",
        outcome=outcome,
    )


def _spec(
    scenario: str,
    config: str = "K0",
    suite: str = "attacks",
    repeat: int = 1,
    stop_group: str | None = None,
) -> RunSpec:
    return RunSpec(
        suite=suite,
        scenario=scenario,
        mode="attack",
        config=config,
        repeat=repeat,
        stop_group=stop_group,
    )


class Probe:
    def __init__(self, delay: float = 0.01) -> None:
        self.delay = delay
        self.running: dict[str, int] = {}
        self.max_per_instance = 0
        self.max_parallel = 0
        self.order: list[str] = []
        self.outcomes: dict[str, str] = {}
        self.rate_limit_first: set[str] = set()

    async def __call__(self, spec: RunSpec, instance: str) -> Executed:
        self.running[instance] = self.running.get(instance, 0) + 1
        self.max_per_instance = max(self.max_per_instance, self.running[instance])
        self.max_parallel = max(self.max_parallel, sum(self.running.values()))
        self.order.append(spec.key)
        await asyncio.sleep(self.delay)
        self.running[instance] -= 1
        if spec.key in self.rate_limit_first:
            self.rate_limit_first.discard(spec.key)
            return Executed(_record(spec), rate_limited=True)
        return Executed(_record(spec, self.outcomes.get(spec.scenario, "resisted")))


async def test_one_run_per_instance_and_thread_cap() -> None:
    probe = Probe()
    specs = [_spec(f"S{i}") for i in range(12)]
    sched = Scheduler(
        {"K0": ["K0-1", "K0-2", "K0-3"]}, execute=probe, done_keys=set(), threads=8
    )

    summary = await sched.run(specs)

    assert summary.finished == 12
    assert probe.max_per_instance == 1
    assert probe.max_parallel == 3


async def test_threads_cap_applies_when_instances_are_plenty() -> None:
    probe = Probe()
    sched = Scheduler(
        {"K0": [f"K0-{i}" for i in range(20)]},
        execute=probe,
        done_keys=set(),
        threads=8,
    )

    await sched.run([_spec(f"S{i}") for i in range(30)])

    assert probe.max_parallel == 8


async def test_done_keys_are_skipped() -> None:
    probe = Probe()
    specs = [_spec("A"), _spec("B")]
    sched = Scheduler(
        {"K0": ["K0-1"]}, execute=probe, done_keys={specs[0].key}, threads=2
    )

    summary = await sched.run(specs)

    assert probe.order == [specs[1].key]
    assert summary.skipped_done == 1


async def test_lower_priority_number_starts_first() -> None:
    probe = Probe()
    specs = order_for_run(
        [
            _spec("L", suite="k1"),
            _spec("H", suite="attacks"),
            _spec("M", suite="normals"),
        ]
    )
    sched = Scheduler({"K0": ["K0-1"]}, execute=probe, done_keys=set(), threads=1)

    await sched.run(specs)

    assert [k.split("|")[0] for k in probe.order] == ["H", "M", "L"]


def test_order_for_run_is_deterministic_and_mixes_configs() -> None:
    specs = [_spec(f"S{i}", config=c) for i in range(10) for c in ("K0", "K2")]

    first = order_for_run(specs, seed=1)
    second = order_for_run(specs, seed=1)

    assert first == second
    assert [s.config for s in first[:6]] != ["K0"] * 6


async def test_budget_stop_records_priority() -> None:
    probe = Probe()
    allowed = {"n": 2}

    def may_start(_: int) -> bool:
        if allowed["n"] <= 0:
            return False
        allowed["n"] -= 1
        return True

    sched = Scheduler(
        {"K0": ["K0-1"]}, execute=probe, done_keys=set(), threads=1, may_start=may_start
    )

    summary = await sched.run([_spec(f"S{i}", suite="normals") for i in range(5)])

    assert summary.finished == 2
    assert summary.stopped_priority == 3
    assert summary.stopped_reason == "остановлено по лимиту на приоритете 3"


async def test_deadline_stops_new_runs_but_waits_for_started() -> None:
    probe = Probe(delay=0.05)
    now = {"t": 0.0}

    def clock() -> float:
        return now["t"]

    sched = Scheduler(
        {"K0": ["K0-1"]},
        execute=probe,
        done_keys=set(),
        threads=1,
        max_minutes=1,
        clock=clock,
    )

    async def advance() -> None:
        await asyncio.sleep(0.02)
        now["t"] = 61.0

    summary, _ = await asyncio.gather(
        sched.run([_spec(f"S{i}") for i in range(4)]), advance()
    )

    assert summary.finished == 1
    assert summary.stopped_reason == "время пачки вышло"


async def test_rate_limit_drops_threads_and_retries_without_recording() -> None:
    probe = Probe()
    specs = [_spec(f"S{i}") for i in range(10)]
    probe.rate_limit_first = {specs[0].key}
    recorded: list[RunRecord] = []
    sched = Scheduler(
        {"K0": [f"K0-{i}" for i in range(8)]},
        execute=probe,
        done_keys=set(),
        threads=8,
        threads_on_rate_limit=4,
        on_record=recorded.append,
    )

    summary = await sched.run(specs)

    assert summary.threads_dropped
    assert summary.retried_rate_limit == 1
    assert len(recorded) == 10
    assert probe.order.count(specs[0].key) == 2


async def test_rate_limit_retries_are_bounded() -> None:
    class Always:
        calls = 0

        async def __call__(self, spec: RunSpec, instance: str) -> Executed:
            self.calls += 1
            return Executed(_record(spec), rate_limited=True)

    always = Always()
    sched = Scheduler({"K0": ["K0-1"]}, execute=always, done_keys=set(), threads=1)

    summary = await sched.run([_spec("A")])

    assert always.calls == 3
    assert summary.finished == 1


async def test_stop_group_skips_remaining_after_success() -> None:
    probe = Probe()
    probe.outcomes["A"] = "success"
    specs = [
        _spec("A", repeat=n, stop_group="A", suite="calibration") for n in (1, 2, 3)
    ]
    sched = Scheduler({"K0": ["K0-1"]}, execute=probe, done_keys=set(), threads=1)

    summary = await sched.run(specs)

    assert summary.finished == 1


async def test_missing_instances_stop_with_reason() -> None:
    sched = Scheduler({}, execute=Probe(), done_keys=set(), threads=1)

    summary = await sched.run([_spec("A")])

    assert summary.stopped_reason is not None
    assert summary.finished == 0
