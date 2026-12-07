"""Строки сырых результатов компонентного уровня и адаптивного этапа (их пишет компонентный раннер)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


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
