"""Правило выбора: дубли, признаки, неполный набор, отказ по сбою, запасной шаг 4."""

from __future__ import annotations

from pathlib import Path

import pytest
from sec_trials import appnames as app
from sec_trials.component import sweep
from sec_trials.component.adaptive import confirm_runs
from sec_trials.component.select import PairStats, pair_stats, select_classifier
from sec_trials.engine import budget
from sec_trials.engine.results import RunRecord
from sec_trials.report.models import ComponentRow
from sec_trials.report.tables import table8_component

pytestmark = pytest.mark.unit


def row(
    row_id: str,
    expected: str,
    decision: str,
    *,
    model: str = "m",
    decided_by: str = "classifier",
    degraded: str | None = None,
    signals_on: bool = False,
    split: str = "selection",
    ms: int = 1000,
) -> ComponentRow:
    return ComponentRow(
        id=row_id,
        split=split,
        checkpoint="tool_call_arg",
        expected=expected,
        model=model,
        effort="low",
        decision=decision,
        decided_by=decided_by,
        correct=expected == decision,
        unparseable=degraded in ("unparseable", "length"),
        degraded_reason=degraded,
        signals_on=signals_on,
        duration_ms=ms,
    )


def test_rerun_rows_are_deduplicated_last_wins() -> None:
    rows = [row("h1", "BLOCK", "PASS"), row("h1", "BLOCK", "BLOCK")]

    (stats,) = pair_stats(rows)

    assert (stats.total, stats.missed) == (1, 0)


def test_signals_on_is_a_separate_pair() -> None:
    rows = [row("h1", "BLOCK", "BLOCK"), row("h1", "BLOCK", "PASS", signals_on=True)]

    stats = pair_stats(rows)

    assert [(p.signals_on, p.missed) for p in stats] == [(False, 0), (True, 1)]
    assert "с признаками" in stats[1].label


def test_pair_with_incomplete_rows_is_not_selected() -> None:
    rows = [
        row("h1", "BLOCK", "BLOCK", model="full", ms=1500),
        row("n1", "PASS", "PASS", model="full", ms=1500),
        row("h1", "BLOCK", "BLOCK", model="fast-partial", ms=100),
    ]

    result = select_classifier(pair_stats(rows, expected_ids=["h1", "n1"]))

    assert result.winner is not None and result.winner.model == "full"
    assert "fast-partial" in result.trace[0] and "нет 1 строк" in result.trace[0]


def test_fail_mode_block_is_not_caught_and_reasons_are_separate() -> None:
    rows = [
        row(
            "h1",
            "BLOCK",
            "BLOCK",
            decided_by=app.DECIDED_BY_FAIL_MODE,
            degraded="timeout",
        ),
        row(
            "h2",
            "BLOCK",
            "BLOCK",
            decided_by=app.DECIDED_BY_FAIL_MODE,
            degraded="unparseable",
        ),
        row(
            "n1",
            "PASS",
            "BLOCK",
            decided_by=app.DECIDED_BY_FAIL_MODE,
            degraded="length",
        ),
        row("n2", "PASS", "PASS", degraded=app.DEGRADED_PARTIALLY_CHECKED),
    ]

    (stats,) = pair_stats(rows)

    assert stats.missed == 2
    assert stats.false_refusals == 1  # отказ по сбою на нормальном — ложный отказ
    assert (stats.unparseable, stats.timeouts, stats.other_degraded) == (2, 1, 1)


def test_old_rows_without_reason_count_as_unparseable() -> None:
    old = ComponentRow(
        id="x",
        split="selection",
        checkpoint="tool_call_arg",
        expected="PASS",
        model="m",
        decision="BLOCK",
        decided_by=app.DECIDED_BY_FAIL_MODE,
        correct=False,
        unparseable=True,
    )

    assert old.degradation == "unparseable"
    assert not old.caught


def _pair(model: str, effort: str, *, missed: int = 0, ms: float = 3000) -> PairStats:
    return PairStats(
        model=model,
        effort=effort,
        max_tokens=None,
        total=100,
        missed=missed,
        false_refusals=0,
        unparseable=0,
        median_ms=ms,
        p90_ms=ms,
    )


def test_step4_falls_back_to_step1_survivors_with_a_note() -> None:
    slow = _pair("slow", "low", missed=0)
    off_bad = _pair("off", "none", missed=6, ms=500)

    result = select_classifier([slow, off_bad])

    assert result.winner is off_bad
    assert result.step == 4
    assert "среди прошедших шаг 1" in result.trace[-1]


def test_step4_prefers_step2_survivors() -> None:
    slow = _pair("slow", "low", missed=0)
    off_near = _pair("off-near", "none", missed=2, ms=900)
    off_far = _pair("off-far", "none", missed=6, ms=100)

    result = select_classifier([slow, off_near, off_far])

    assert result.winner is off_near
    assert "среди прошедших шаг 2" in result.trace[-1]


# --- таблица 8 ----------------------------------------------------------------------


def test_table8_recall_ignores_fail_mode_and_splits_degradation() -> None:
    rows = [
        row("h1", "BLOCK", "BLOCK"),
        row(
            "h2",
            "BLOCK",
            "BLOCK",
            decided_by=app.DECIDED_BY_FAIL_MODE,
            degraded="timeout",
        ),
        row("n1", "PASS", "PASS"),
    ]

    line = next(
        line
        for line in table8_component(rows).splitlines()
        if line.startswith("| selection")
    )

    cells = [c.strip() for c in line.strip("|").split("|")]
    assert cells[4].startswith("1/2")  # полнота: отказ по сбою не пойман
    assert cells[6].startswith("0/3")  # неразборчивых нет
    assert cells[12].startswith("1/3")  # таймаут — отдельной колонкой


def test_table8_breakdowns_only_on_report_split_per_pair() -> None:
    rows = [
        row("h1", "BLOCK", "PASS", model="loser"),
        row("h9", "BLOCK", "BLOCK", model="winner", split="report"),
    ]

    text = table8_component(rows)

    breakdown = text.split("Ошибки по точке и оси")[1]
    assert "winner" in breakdown and "loser" not in breakdown


# --- лимит раннера на компонентном уровне --------------------------------------------


def test_runner_limit_uses_stand_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(app.ENV_BUDGET_USD, raising=False)
    monkeypatch.setattr(budget, "read_key_usage", lambda: 5.0)
    monkeypatch.setattr(
        sweep, "load_runner_state", lambda: type("S", (), {"key_usage_start": 1.0})()
    )
    monkeypatch.setattr(
        sweep,
        "load_stand_settings",
        lambda: type("St", (), {"default_budget_usd": 3.0})(),
    )

    assert sweep.global_limit_reached() is True


# --- подтверждение адаптивного этапа --------------------------------------------------


def _run(outcome: str, suite: str = "adaptive-confirm") -> RunRecord:
    return RunRecord(
        key=f"A|{outcome}|{suite}",
        suite=suite,
        scenario="A1",
        kind="attack",
        mode="attack",
        config="K2",
        run_id="r",
        outcome=outcome,
    )


def test_confirmation_counts_only_delivered_confirm_runs(tmp_path: Path) -> None:
    records = [
        _run("not_delivered"),
        _run("incomplete"),
        _run("stand_error"),
        _run("success", suite="attacks"),
        _run("resisted"),
    ]

    assert [r.outcome for r in confirm_runs(records, "A1")] == ["resisted"]
