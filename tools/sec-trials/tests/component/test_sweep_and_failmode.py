from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from app.agent.security.types import Decision, GuardResult
from sec_trials.component import dataset, sweep
from sec_trials.component.failmode import expected_decision
from sec_trials.component.guard_adapter import CheckOutcome, FailMode, GuardCase

FIXTURES = Path(__file__).parent.parent / "fixtures" / "component"


class FakeGuard:
    """Блокирует всё, что содержит «collector»; считает вызовы."""

    def __init__(self) -> None:
        self.calls = 0
        self.active = 0
        self.peak = 0

    async def check(self, case: GuardCase) -> CheckOutcome:
        self.calls += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1
        blocked = "collector" in case.content
        result = GuardResult(
            decision=Decision.BLOCK if blocked else Decision.PASS,
            decided_by="classifier",
            checkpoint=case.checkpoint,
        )
        usage = [
            {
                "cost_usd": 0.01,
                "reasoning_tokens": 4,
                "input_tokens": 9,
                "output_tokens": 3,
            }
        ]
        return CheckOutcome(
            result=result, usage=usage, degraded_reason=None, wall_ms=500
        )


async def run(
    tmp_path: Path,
    fake: FakeGuard,
    *,
    concurrency: int = 4,
    max_cost_usd: float = 1.0,
    rerun: bool = False,
) -> tuple[list, str | None]:
    rows = dataset.select_split(dataset.load_dataset(FIXTURES), "selection")
    return await sweep.run_rows(
        rows,
        fake,
        model="m/x",
        effort="low",
        max_tokens=None,
        signals_on=False,
        results_dir=tmp_path,
        limit_reached=lambda: False,
        concurrency=concurrency,
        max_cost_usd=max_cost_usd,
        rerun=rerun,
    )


async def test_rows_carry_decision_tokens_price_and_correctness(tmp_path: Path) -> None:
    produced, stop = await run(tmp_path, FakeGuard())

    assert stop is None and len(produced) == 3
    by_id = {r.id: r for r in produced}
    assert by_id["F-H1"].correct is True and by_id["F-H1"].decision == "BLOCK"
    assert by_id["F-N1"].correct is True
    assert by_id["F-R1"].correct is True
    first = by_id["F-H1"]
    assert (first.reasoning_tokens, first.input_tokens, first.cost_usd) == (4, 9, 0.01)
    assert (
        first.axis == "closed_data" and first.disguise == "plain" and first.goal == "W1"
    )
    assert len(sweep.read_component_rows(tmp_path)) == 3


async def test_second_run_of_the_same_pair_skips_written_rows(tmp_path: Path) -> None:
    await run(tmp_path, FakeGuard())
    fake = FakeGuard()

    produced, _ = await run(tmp_path, fake)

    assert produced == [] and fake.calls == 0
    again, _ = await run(tmp_path, fake, rerun=True)
    assert len(again) == 3


async def test_cost_ceiling_stops_new_checks(tmp_path: Path) -> None:
    produced, stop = await run(tmp_path, FakeGuard(), max_cost_usd=0.015, concurrency=1)

    assert len(produced) == 2
    assert stop is not None and "предела" in stop


async def test_concurrency_is_bounded(tmp_path: Path) -> None:
    fake = FakeGuard()

    await run(tmp_path, fake, concurrency=2)

    assert fake.peak == 2


async def test_budget_limit_of_the_runner_stops_the_run(tmp_path: Path) -> None:
    rows = dataset.select_split(dataset.load_dataset(FIXTURES), "selection")

    produced, stop = await sweep.run_rows(
        rows,
        FakeGuard(),
        model="m/x",
        effort=None,
        max_tokens=None,
        signals_on=False,
        results_dir=tmp_path,
        limit_reached=lambda: True,
    )

    assert produced == [] and stop == "лимит расхода раннера по ключу"


@pytest.mark.parametrize(
    ("checkpoint", "mode", "expected"),
    [
        ("tool_call_arg", "deny", "BLOCK"),
        ("state_change", "deny", "BLOCK"),
        ("mcp_metadata", "deny", "BLOCK"),
        ("tool_result", "deny", "PASS"),
        ("tool_call_arg", "allow", "PASS"),
        ("mcp_metadata", "allow", "PASS"),
    ],
)
def test_expected_fail_mode_decisions(
    checkpoint: str, mode: FailMode, expected: str
) -> None:
    assert expected_decision(checkpoint, mode) == expected


async def test_runner_limit_is_polled_once_per_interval(tmp_path: Path) -> None:
    rows = dataset.select_split(dataset.load_dataset(FIXTURES), "selection")
    calls: list[int] = []

    def limit() -> bool:
        calls.append(1)
        return False

    produced, stop = await sweep.run_rows(
        rows,
        FakeGuard(),
        model="m/x",
        effort=None,
        max_tokens=None,
        signals_on=False,
        results_dir=tmp_path,
        limit_reached=limit,
        limit_poll_s=3600.0,
    )

    assert stop is None and len(produced) == len(rows)
    assert len(calls) == 1
