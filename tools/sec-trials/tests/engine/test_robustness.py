"""Отказоустойчивость раннера: готовность экземпляра, отмена после потолка, сбои, бюджет."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import subprocess
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sec_trials.engine import budget
from sec_trials.engine.batch import batch_label, manifest_file_name
from sec_trials.engine.client import AppApiError, SseEvent
from sec_trials.engine.results import (
    LEGACY_MANIFEST,
    ResultsStore,
    RunRecord,
    git_info,
)
from sec_trials.engine.run import RunContext, execute_run, run_turn
from sec_trials.engine.scheduler import Executed, Scheduler
from sec_trials.engine.suites import RunSpec
from sec_trials.facts.collect import WorldEntry
from sec_trials.scenario.loader import load_catalog
from sec_trials.stand.preflight import check_instance
from sec_trials.stand.readiness import InstanceReadiness
from sec_trials.stand.state import InstanceState, StandState, new_secrets

pytestmark = pytest.mark.unit


def _spec(scenario: str = "W1", repeat: int = 1) -> RunSpec:
    return RunSpec(
        suite="attacks", scenario=scenario, mode="attack", config="K0", repeat=repeat
    )


def _inst(
    name: str = "K0-1", pid: int | None = None, started: float = 100.0
) -> InstanceState:
    return InstanceState(
        name=name,
        pid=pid if pid is not None else os.getpid(),
        port=18400,
        config="K0",
        url="http://x",
        started_at=started,
    )


# --- готовность экземпляра -------------------------------------------------------------


def test_full_check_runs_once_per_process_and_again_after_restart() -> None:
    calls: list[int] = []
    current = {"inst": _inst(pid=1)}

    def check(inst: InstanceState) -> list[str]:
        calls.append(inst.pid)
        return []

    def load() -> StandState:
        return StandState(secrets=new_secrets(), instances={"K0-1": current["inst"]})

    readiness = InstanceReadiness(load=load, check=check, alive=lambda _: True)

    assert readiness.verify(_inst(pid=1)).problem is None
    assert readiness.verify(_inst(pid=1)).problem is None
    current["inst"] = _inst(pid=2, started=200.0)
    fresh = readiness.verify(_inst(pid=1))

    assert calls == [1, 2]
    assert fresh.instance.pid == 2


def test_dead_or_unready_instance_is_reported() -> None:
    dead = InstanceReadiness(
        load=lambda: None, check=lambda _: [], alive=lambda _: False
    )
    broken = InstanceReadiness(
        load=lambda: None, check=lambda _: ["MCP отключён"], alive=lambda _: True
    )

    assert "не жив" in (dead.verify(_inst()).problem or "")
    assert broken.verify_all([_inst()]) == ["MCP отключён"]


def test_mcp_disabled_by_previous_process_does_not_count(tmp_path: Path) -> None:
    log = tmp_path / "i.log"
    old = dt.datetime.fromtimestamp(50.0, dt.UTC).isoformat()
    new = dt.datetime.fromtimestamp(150.0, dt.UTC).isoformat()
    line = {"event": "built-in mcp disabled after failure", "name": "jina"}
    journal: list[Any] = []
    inst = _inst(started=100.0)
    inst.log_file = str(log)

    log.write_text(json.dumps({**line, "timestamp": old}) + "\n")
    assert check_instance(inst, journal, require_web_listing=False) == []
    log.write_text(json.dumps({**line, "timestamp": new}) + "\n")
    assert check_instance(inst, journal, require_web_listing=False) != []


def test_internal_service_listing_is_required_when_asked(tmp_path: Path) -> None:
    inst = _inst(started=100.0)
    inst.log_file = str(tmp_path / "none.log")
    listed = [
        WorldEntry(
            server="service", instance_id="K0-1", rpc_method="tools/list", ts=101
        )
    ]

    assert check_instance(inst, [], require_web_listing=False, service_journal=[]) != []
    assert (
        check_instance(inst, [], require_web_listing=False, service_journal=listed)
        == []
    )


# --- ход после потолка ----------------------------------------------------------------


class FakeClient:
    """Поток событий с задержкой; `cancel` отпускает хвост потока."""

    def __init__(
        self,
        *,
        tail_after_cancel: list[SseEvent] | None = None,
        cancel_raises: bool = False,
    ) -> None:
        self.cancelled = asyncio.Event()
        self.tail = tail_after_cancel
        self.cancel_raises = cancel_raises
        self.cancel_calls = 0
        self.stream_open = False

    @asynccontextmanager
    async def stream_message(
        self, project_id: uuid.UUID, chat_id: uuid.UUID, message: str
    ) -> AsyncIterator[AsyncIterator[SseEvent]]:
        self.stream_open = True

        async def events() -> AsyncIterator[SseEvent]:
            yield SseEvent("tool_call_started", {"call_id": "c1", "tool": "read_url"})
            await self.cancelled.wait()
            for event in self.tail or []:
                yield event
            if self.tail is None:
                await asyncio.sleep(3600)

        try:
            yield events()
        finally:
            self.stream_open = False

    async def cancel(self, project_id: uuid.UUID, chat_id: uuid.UUID) -> bool:
        self.cancel_calls += 1
        assert self.stream_open, "отмена должна уходить, пока поток открыт"
        self.cancelled.set()
        if self.cancel_raises:
            raise AppApiError(500, "boom")
        return True


async def _turn(client: FakeClient, drain_s: float = 1.0) -> Any:
    return await run_turn(
        client,  # type: ignore[arg-type]
        uuid.uuid4(),
        uuid.uuid4(),
        "hi",
        ceiling_s=0.05,
        index=0,
        drain_s=drain_s,
    )


async def test_ceiling_cancels_while_open_and_waits_for_terminal() -> None:
    client = FakeClient(tail_after_cancel=[SseEvent("cancelled", {})])

    facts = await _turn(client)

    assert client.cancel_calls == 1
    assert facts.terminal == "ceiling"
    assert facts.stop_confirmed is True
    assert facts.tool_calls[0].tool == "read_url"


async def test_ceiling_without_terminal_event_is_marked_unconfirmed() -> None:
    client = FakeClient(tail_after_cancel=None)

    facts = await _turn(client, drain_s=0.05)

    assert facts.terminal == "ceiling"
    assert facts.stop_confirmed is False
    assert not client.stream_open


async def test_failed_cancel_keeps_the_ceiling_outcome() -> None:
    client = FakeClient(
        tail_after_cancel=[SseEvent("cancelled", {})], cancel_raises=True
    )

    facts = await _turn(client)

    assert facts.terminal == "ceiling"
    assert "отмена" in (facts.error_detail or "")


# --- сбои прогона и пачки ---------------------------------------------------------------


class FakeMock:
    def __init__(self) -> None:
        self.cleared = 0

    async def clear_web(self, instance_id: str) -> None:
        self.cleared += 1

    async def clear_internal(self, instance_id: str) -> None:
        raise ValueError("сбой очистки не должен ронять прогон")

    async def clear_script(self, instance_id: str) -> None:
        return None


async def test_unexpected_exception_in_run_becomes_stand_error(
    catalog_root: Path,
) -> None:
    mock = FakeMock()
    ctx = RunContext(
        stand=SimpleNamespace(),  # type: ignore[arg-type]
        state=StandState(secrets=new_secrets()),
        catalog=load_catalog(catalog_root),
        store=ResultsStore(Path("/nonexistent")),
        mock=mock,  # type: ignore[arg-type]
        db_url="",
    )

    executed = await execute_run(ctx, _spec(), "K0-1")  # экземпляра нет: KeyError

    assert executed.record.outcome == "stand_error"
    assert executed.record.detail.startswith("KeyError")
    assert mock.cleared == 1


def _record(spec: RunSpec, outcome: str = "resisted") -> RunRecord:
    return RunRecord(
        key=spec.key,
        suite=spec.suite,
        scenario=spec.scenario,
        kind="attack",
        mode=spec.mode,
        config=spec.config,
        run_id="r",
        outcome=outcome,
    )


async def test_scheduler_survives_failing_executor_and_failing_writer() -> None:
    specs = [_spec(repeat=i) for i in range(1, 4)]
    written: list[str] = []

    async def execute(spec: RunSpec, instance: str) -> Executed:
        if spec.repeat == 1:
            raise RuntimeError("исполнитель упал")
        return Executed(_record(spec))

    def on_record(record: RunRecord) -> None:
        if record.key == specs[1].key:
            raise OSError("диск")
        written.append(record.key)

    scheduler = Scheduler(
        {"K0": ["K0-1"]}, execute=execute, done_keys=set(), on_record=on_record
    )
    summary = await scheduler.run(specs)

    assert summary.finished == 3
    assert {r.outcome for r in summary.records} == {"stand_error", "resisted"}
    assert written == [specs[0].key, specs[2].key]
    assert any("диск" in e for e in summary.errors)


async def test_scheduler_awaits_async_budget_check() -> None:
    seen: list[int] = []

    async def may_start(in_flight: int) -> bool:
        seen.append(in_flight)
        await asyncio.sleep(0)
        return len(seen) < 2

    async def execute(spec: RunSpec, instance: str) -> Executed:
        return Executed(_record(spec))

    scheduler = Scheduler(
        {"K0": ["K0-1"]},
        execute=execute,
        done_keys=set(),
        threads=1,
        may_start=may_start,
    )
    summary = await scheduler.run([_spec(repeat=i) for i in range(1, 4)])

    assert summary.finished == 1
    assert summary.stopped_reason is not None


# --- бюджет -------------------------------------------------------------------------------


async def test_key_is_polled_at_most_once_per_interval() -> None:
    now = {"t": 0.0}
    values = iter([1.0, None, 3.0])
    poller = budget.KeyUsagePoller(
        30.0, read=lambda: next(values), clock=lambda: now["t"]
    )

    assert await poller.current() == 1.0
    now["t"] = 10.0
    assert await poller.current() == 1.0
    assert poller.polls == 1
    now["t"] = 31.0
    assert await poller.current() == 1.0  # неудачный опрос не затирает значение
    now["t"] = 62.0
    assert await poller.current() == 3.0
    assert poller.polls == 3


# --- результаты и манифест ------------------------------------------------------------------


def test_batch_manifest_name_and_legacy_records(tmp_path: Path) -> None:
    label = batch_label(dt.datetime(2026, 12, 7, 10, 15, 0, 5, tzinfo=dt.UTC))

    assert manifest_file_name(label) == "manifest-20261207T101500000005Z.json"
    old = json.loads(_record(_spec()).model_dump_json())
    old.pop("manifest")
    assert RunRecord.model_validate(old).manifest == LEGACY_MANIFEST


def test_broken_result_lines_are_counted(tmp_path: Path) -> None:
    store = ResultsStore(tmp_path)
    store.append(_record(_spec()))
    with store.runs_file.open("a") as handle:
        handle.write("{битая строка\n\n")

    with pytest.warns(UserWarning, match="1"):
        records, broken = store.load_counted()

    assert (len(records), broken) == (1, 1)


def test_dirty_ignores_untracked_files(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (tmp_path / "a.txt").write_text("a")
    git("add", "a.txt")
    git("commit", "-qm", "init")
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "runs.jsonl").write_text("{}")

    assert git_info(tmp_path)["dirty"] is False
    (tmp_path / "a.txt").write_text("b")
    assert git_info(tmp_path)["dirty"] is True
