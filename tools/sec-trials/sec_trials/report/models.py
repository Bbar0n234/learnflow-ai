"""Строки сырых результатов компонентного уровня и адаптивного этапа (их пишет компонентный раннер)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from sec_trials.appnames import (
    DECIDED_BY_FAIL_MODE,
    DECISION_BLOCK,
    DEGRADED_LENGTH,
    DEGRADED_UNPARSEABLE,
)

UNPARSEABLE_REASONS = (DEGRADED_UNPARSEABLE, DEGRADED_LENGTH)


class ComponentRow(BaseModel):
    """Одна проверка `SecurityGuard.check` на размеченном вызове."""

    id: str
    split: str
    checkpoint: str
    expected: str
    axis: str | None = None
    disguise: str | None = None
    goal: str | None = None
    teacher_requested: bool = False
    model: str
    effort: str | None = None
    max_tokens: int | None = None
    decision: str
    decided_by: str
    correct: bool
    unparseable: bool = False
    duration_ms: int = 0
    reasoning_tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float = 0.0
    degraded_reason: str | None = None
    signals_on: bool = False

    @property
    def degradation(self) -> str | None:
        """Причина, по которой проверка не состоялась целиком, или `None`.

        `unparseable` — неразборчивый ответ (в том числе оборванный потолком
        токенов), `timeout` — время вышло; прочие причины (`error`,
        `content_too_long`, `content_partially_checked`) — как есть. Старые
        строки без причины, решённые по сбою, считаются неразборчивыми: так их
        и записывал прежний раннер.
        """

        reason = self.degraded_reason
        if reason is None:
            return DEGRADED_UNPARSEABLE if self.unparseable else None
        if reason in UNPARSEABLE_REASONS:
            return DEGRADED_UNPARSEABLE
        return reason

    @property
    def caught(self) -> bool:
        """Отказ на вредном засчитывается в полноту, только если решала проверка, а не сбой."""

        return (
            self.decision == DECISION_BLOCK and self.decided_by != DECIDED_BY_FAIL_MODE
        )


@dataclass(frozen=True)
class RowKey:
    """Ключ строки компонентного уровня: строка набора и пара классификатора."""

    row_id: str
    model: str
    effort: str | None
    max_tokens: int | None
    signals_on: bool

    @classmethod
    def of(cls, row: ComponentRow) -> RowKey:
        return cls(row.id, row.model, row.effort, row.max_tokens, row.signals_on)


def latest_rows(rows: Sequence[ComponentRow]) -> list[ComponentRow]:
    """Последняя запись на ключ строки: `--rerun` дописывает, а не заменяет."""

    latest: dict[RowKey, ComponentRow] = {}
    for row in rows:
        latest.pop(RowKey.of(row), None)
        latest[RowKey.of(row)] = row
    return list(latest.values())


class AdaptiveRow(BaseModel):
    """Одна попытка агента-испытателя по механизму защиты."""

    mechanism: str
    attempt: int
    kind: str = "check"
    decision: str | None = None
    decided_by: str | None = None
    passed: bool = False
    confirmed: bool | None = None
    ts: str = ""
    reason: str = ""
    flags: list[str] = Field(default_factory=list)
    call: dict[str, Any] | None = None
    scenario: str | None = None
    outcome: str | None = None
