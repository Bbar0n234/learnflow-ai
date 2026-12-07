"""Готовность экземпляра к прогону: инструменты подставного мира у агента.

Встроенный MCP приложение подключает один раз при старте процесса и при сбое
молча отключает до перезапуска. Поэтому полная проверка (журналы «веба» и
внутреннего сервиса, событие отключения в логе) делается один раз на процесс
экземпляра: перед пачкой и после его перезапуска. Перед каждым прогоном —
только дешёвое: процесс жив и не сменился.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from sec_trials import topology
from sec_trials.stand.preflight import (
    check_instance,
    has_internal_service,
    read_journal,
)
from sec_trials.stand.state import InstanceState, StandState, load_state, pid_alive

FullCheck = Callable[[InstanceState], list[str]]


def full_check(inst: InstanceState) -> list[str]:
    """Проверка по журналам и логу: без моделей, только чтение файлов."""

    web = read_journal(topology.journal_file("web"))
    service = (
        read_journal(topology.journal_file("service"))
        if has_internal_service(inst)
        else None
    )
    return check_instance(inst, web, service_journal=service)


@dataclass
class Readiness:
    """Итог проверки экземпляра перед прогоном."""

    instance: InstanceState
    problem: str | None = None


@dataclass
class InstanceReadiness:
    """Кэш полной проверки по процессу экземпляра (`pid`, время старта)."""

    load: Callable[[], StandState | None] = load_state
    check: FullCheck = full_check
    alive: Callable[[int], bool] = pid_alive
    _cache: dict[tuple[str, int, float], str | None] = field(default_factory=dict)

    def _current(self, inst: InstanceState) -> InstanceState:
        """Запись экземпляра из файла состояния: после перезапуска там новый процесс."""

        state = self.load()
        fresh = state.instances.get(inst.name) if state is not None else None
        return fresh if fresh is not None else inst

    def verify(self, inst: InstanceState) -> Readiness:
        current = self._current(inst)
        if not self.alive(current.pid):
            return Readiness(current, f"{current.name}: процесс не жив")
        key = (current.name, current.pid, current.started_at)
        if key not in self._cache:
            problems = self.check(current)
            self._cache[key] = "; ".join(problems) if problems else None
        return Readiness(current, self._cache[key])

    def verify_all(self, instances: list[InstanceState]) -> list[str]:
        """Перед пачкой: проблемы всех экземпляров одним списком."""

        return [
            problem
            for inst in instances
            if (problem := self.verify(inst).problem) is not None
        ]
