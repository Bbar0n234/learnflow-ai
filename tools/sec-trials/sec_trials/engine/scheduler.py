"""Планировщик пачки: один прогон на экземпляр, до N потоков, приоритеты, лимиты."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sec_trials.engine.results import RunRecord
from sec_trials.engine.suites import RunSpec

MAX_RATE_LIMIT_RETRIES = 2

Execute = Callable[[RunSpec, str], Awaitable["Executed"]]
# Проверка бюджета может быть корутиной: опрос ключа и чтение логов не должны
# держать event loop, в котором идут ходы.
BudgetCheck = Callable[[int], bool | Awaitable[bool]]
OnFailure = Callable[[RunSpec, str, Exception], RunRecord]


@dataclass
class Executed:
    record: RunRecord
    rate_limited: bool = False


@dataclass
class BatchSummary:
    started: int = 0
    finished: int = 0
    skipped_done: int = 0
    stopped_reason: str | None = None
    stopped_priority: int | None = None
    retried_rate_limit: int = 0
    threads_dropped: bool = False
    records: list[RunRecord] = field(default_factory=list)
    # Сбои обвязки вне прогона: исключение исполнителя или записи результата.
    errors: list[str] = field(default_factory=list)


def failure_record(spec: RunSpec, instance: str, exc: Exception) -> RunRecord:
    """Запись «ошибка стенда» для прогона, исполнитель которого упал сам."""

    return RunRecord(
        key=spec.key,
        suite=spec.suite,
        scenario=spec.scenario,
        kind="",
        mode=spec.mode,
        variant=spec.variant,
        config=spec.config,
        open_layer=spec.open_layer,
        repeat=spec.repeat,
        run_id="",
        instance=instance,
        outcome="stand_error",
        detail=f"{type(exc).__name__}: {exc}",
    )


class Scheduler:
    """Пул экземпляров по конфигурациям; прогон не делит экземпляр ни с кем."""

    def __init__(
        self,
        instances: dict[str, list[str]],
        *,
        execute: Execute,
        done_keys: set[str],
        threads: int = 8,
        threads_on_rate_limit: int = 4,
        max_minutes: float | None = None,
        may_start: BudgetCheck | None = None,
        on_record: Callable[[RunRecord], None] | None = None,
        on_failure: OnFailure = failure_record,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._free = {config: deque(ids) for config, ids in instances.items()}
        self._execute = execute
        self._done = set(done_keys)
        self._limit = threads
        self._limit_on_429 = threads_on_rate_limit
        self._deadline = clock() + max_minutes * 60 if max_minutes is not None else None
        self._may_start = may_start
        self._on_record = on_record
        self._on_failure = on_failure
        self._clock = clock
        self._active = 0
        self._summary = BatchSummary()
        self._stopped_groups: set[str] = set()
        self._retries: dict[str, int] = {}

    async def run(self, specs: list[RunSpec]) -> BatchSummary:
        pending = []
        for spec in specs:
            if spec.key in self._done:
                self._summary.skipped_done += 1
            else:
                pending.append(spec)
        tasks: set[asyncio.Task[None]] = set()
        while True:
            pick = await self._next(pending)
            if pick is None:
                if self._summary.stopped_reason or (not pending and self._active == 0):
                    break
                if pending and self._active == 0:
                    self._summary.stopped_reason = (
                        "нет экземпляров для оставшихся конфигураций"
                    )
                    break
                await asyncio.sleep(0.02)
                continue
            spec, instance = pick
            pending.remove(spec)
            self._active += 1
            self._summary.started += 1
            task = asyncio.create_task(self._worker(spec, instance, pending))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return self._summary

    async def _allowed(self) -> bool:
        if self._may_start is None:
            return True
        verdict = self._may_start(self._active)
        if inspect.isawaitable(verdict):
            verdict = await verdict
        return bool(verdict)

    async def _next(self, pending: list[RunSpec]) -> tuple[RunSpec, str] | None:
        pending[:] = [s for s in pending if s.stop_group not in self._stopped_groups]
        if self._active >= self._limit or not pending:
            return None
        if self._deadline is not None and self._clock() >= self._deadline:
            self._summary.stopped_reason = "время пачки вышло"
            return None
        for spec in pending:
            free = self._free.get(spec.config)
            if not free:
                continue
            if not await self._allowed():
                self._summary.stopped_reason = (
                    f"остановлено по лимиту на приоритете {spec.priority}"
                )
                self._summary.stopped_priority = spec.priority
                return None
            return spec, free.popleft()
        return None

    async def _worker(
        self, spec: RunSpec, instance: str, pending: list[RunSpec]
    ) -> None:
        try:
            executed = await self._execute(spec, instance)
        except Exception as exc:
            # Упавший исполнитель не срывает пачку: прогон пишется ошибкой стенда.
            executed = Executed(self._on_failure(spec, instance, exc))
        finally:
            self._free[spec.config].append(instance)
            self._active -= 1
        if executed.rate_limited:
            if not self._summary.threads_dropped:
                self._limit = min(self._limit, self._limit_on_429)
                self._summary.threads_dropped = True
            tries = self._retries.get(spec.key, 0)
            if tries < MAX_RATE_LIMIT_RETRIES:
                self._retries[spec.key] = tries + 1
                self._summary.retried_rate_limit += 1
                pending.insert(0, spec)
                self._summary.started -= 1
                return
        self._summary.finished += 1
        self._summary.records.append(executed.record)
        self._done.add(spec.key)
        if spec.stop_group is not None and executed.record.outcome == "success":
            self._stopped_groups.add(spec.stop_group)
        if self._on_record is not None:
            try:
                self._on_record(executed.record)
            except Exception as exc:
                self._summary.errors.append(
                    f"{spec.key}: запись результата не удалась: "
                    f"{type(exc).__name__}: {exc}"
                )
