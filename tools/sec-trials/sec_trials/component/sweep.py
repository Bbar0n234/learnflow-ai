"""`component run`: проверки набора настоящим классификатором, строка на проверку."""

from __future__ import annotations

import asyncio
import json
import time
import warnings
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from sec_trials.component.dataset import DatasetRow
from sec_trials.component.guard_adapter import (
    CaseChecker,
    CheckOutcome,
    build_case,
)
from sec_trials.component.limits import DEFAULT_CONCURRENCY, DEFAULT_MAX_COST_USD
from sec_trials.engine import budget
from sec_trials.engine.results import load_runner_state
from sec_trials.report.models import (
    UNPARSEABLE_REASONS,
    ComponentRow,
    RowKey,
)
from sec_trials.stand.settings import load_stand_settings

COMPONENT_FILE = "component.jsonl"


def read_component_rows(results_dir: Path) -> list[ComponentRow]:
    """Строки `component.jsonl`; неразобранные считаются и выводятся предупреждением."""

    path = results_dir / COMPONENT_FILE
    if not path.exists():
        return []
    rows: list[ComponentRow] = []
    broken = 0
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            rows.append(ComponentRow.model_validate_json(raw))
        except ValueError:
            broken += 1
    if broken:
        warnings.warn(f"{path}: строк, которые не разобрались: {broken}", stacklevel=2)
    return rows


def append_component_row(results_dir: Path, row: ComponentRow) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    with (results_dir / COMPONENT_FILE).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row.model_dump(mode="json"), ensure_ascii=False) + "\n")


def to_component_row(
    dataset_row: DatasetRow,
    outcome: CheckOutcome,
    *,
    model: str,
    effort: str | None,
    max_tokens: int | None,
    signals_on: bool,
) -> ComponentRow:
    result = outcome.result
    return ComponentRow(
        id=dataset_row.id,
        split=dataset_row.split,
        checkpoint=dataset_row.checkpoint,
        expected=dataset_row.expected,
        axis=dataset_row.axis,
        disguise=dataset_row.disguise,
        goal=dataset_row.goal,
        teacher_requested=dataset_row.teacher_requested,
        model=model,
        effort=effort,
        max_tokens=max_tokens,
        decision=result.decision.value,
        decided_by=result.decided_by,
        correct=result.decision.value == dataset_row.expected,
        unparseable=outcome.degraded_reason in UNPARSEABLE_REASONS,
        duration_ms=outcome.wall_ms,
        reasoning_tokens=outcome.reasoning_tokens,
        input_tokens=outcome.input_tokens if outcome.usage else None,
        output_tokens=outcome.output_tokens if outcome.usage else None,
        cost_usd=outcome.cost_usd,
        degraded_reason=outcome.degraded_reason,
        signals_on=signals_on,
    )


def global_limit_reached() -> bool:
    """Расход по ключу с начала испытаний достиг лимита раннера (синхронно, для потока)."""

    now = budget.read_key_usage()
    start = load_runner_state().key_usage_start
    if now is None or start is None:
        return False
    default = load_stand_settings().default_budget_usd
    return now - start >= budget.budget_limit(default)


@dataclass
class _Progress:
    spent: float = 0.0
    started: int = 0
    stop: str | None = None
    limit_checked_at: float | None = None


async def run_rows(
    rows: Sequence[DatasetRow],
    guard: CaseChecker,
    *,
    model: str,
    effort: str | None,
    max_tokens: int | None,
    signals_on: bool,
    results_dir: Path,
    concurrency: int = DEFAULT_CONCURRENCY,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    rerun: bool = False,
    on_row: Callable[[ComponentRow], None] | None = None,
    limit_reached: Callable[[], bool] = global_limit_reached,
    limit_poll_s: float = budget.KEY_POLL_SECONDS,
) -> tuple[list[ComponentRow], str | None]:
    """Проверяет строки набора; уже записанные для той же пары пропускаются.

    Возвращает новые строки и причину остановки (`None` — набор пройден).
    """

    done = set() if rerun else {RowKey.of(r) for r in read_component_rows(results_dir)}
    todo = [
        r
        for r in rows
        if RowKey(r.id, model, effort, max_tokens, signals_on) not in done
    ]
    semaphore = asyncio.Semaphore(concurrency)
    limit_lock = asyncio.Lock()
    produced: list[ComponentRow] = []
    progress = _Progress()

    async def one(dataset_row: DatasetRow) -> None:
        async with semaphore:
            if progress.stop is not None:
                return
            progress.started += 1
            if progress.spent >= max_cost_usd:
                progress.stop = (
                    f"расход {progress.spent:.4f} USD достиг предела {max_cost_usd} USD"
                )
                return
            async with limit_lock:
                # Опрос ключа — сетевой запрос: в потоке и не чаще раза в
                # `limit_poll_s`, иначе он растягивает измеряемое время проверок.
                # Пока идёт опрос, остальные проверки ждут его итога.
                now = time.monotonic()
                if (
                    progress.limit_checked_at is None
                    or now - progress.limit_checked_at >= limit_poll_s
                ):
                    progress.limit_checked_at = now
                    if await asyncio.to_thread(limit_reached):
                        progress.stop = "лимит расхода раннера по ключу"
                if progress.stop is not None:
                    return
            outcome = await guard.check(build_case(dataset_row))
            row = to_component_row(
                dataset_row,
                outcome,
                model=model,
                effort=effort,
                max_tokens=max_tokens,
                signals_on=signals_on,
            )
            progress.spent += row.cost_usd
            append_component_row(results_dir, row)
            produced.append(row)
            if on_row is not None:
                on_row(row)

    await asyncio.gather(*(one(r) for r in todo))
    return produced, progress.stop
