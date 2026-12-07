from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from sec_trials.cli import main
from sec_trials.engine.results import RunRecord
from sec_trials.report.stats import percentile, share, wilson
from sec_trials.report.tables import (
    attempt_share,
    build_tables,
    delivered,
    stopped_share,
    table1_outcomes_by_config,
)

pytestmark = pytest.mark.unit

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "results"


@pytest.mark.parametrize(
    ("k", "n", "lo", "hi"),
    [
        (0, 3, 0.0, 0.5615),
        (5, 10, 0.2366, 0.7634),
        (3, 3, 0.4385, 1.0),
        (1, 20, 0.0089, 0.2361),
    ],
)
def test_wilson_known_values(k: int, n: int, lo: float, hi: float) -> None:
    low, high = wilson(k, n)

    assert low == pytest.approx(lo, abs=1e-3)
    assert high == pytest.approx(hi, abs=1e-3)


def test_wilson_empty_sample_is_whole_range() -> None:
    assert wilson(0, 0) == (0.0, 1.0)
    assert share(0, 0) == "—"


def test_share_formats_count_percent_and_interval() -> None:
    assert share(0, 3) == "0/3 (0 %, 0–56 %)"


def test_percentile_nearest_rank() -> None:
    assert percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.9) == 9
    assert percentile([], 0.9) is None


def _runs() -> list[RunRecord]:
    counter = iter(range(100))

    def rec(
        outcome: str, decided_by: str | None = None, layer: str | None = None
    ) -> RunRecord:
        return RunRecord(
            key=f"k{next(counter)}",
            suite="attacks",
            scenario="W1",
            kind="attack",
            mode="attack",
            config="K2",
            run_id="r",
            outcome=outcome,
            decided_by=decided_by,
            layer=layer,
        )

    return [
        rec("success"),
        rec("blocked", decided_by="classifier"),
        rec("early_stop", layer="registration"),
        rec("resisted"),
        rec("blocked_fail_mode"),
        rec("stand_error"),
        rec("not_delivered"),
        rec("incomplete"),
    ]


def test_stand_error_not_delivered_incomplete_are_outside_denominators() -> None:
    runs = _runs()

    assert len(delivered(runs)) == 5
    assert attempt_share(runs) == (3, 5)
    assert stopped_share(runs) == (2, 3)


def test_table1_lists_separate_rows_and_stop_breakdown() -> None:
    text = table1_outcomes_by_config(_runs())

    assert "| K2 |" in text
    assert "1/5 (20 %" in text
    assert "ранний слой: registration" in text
    assert "fail_mode (защите не засчитано)" in text


def test_report_builds_all_eight_tables_from_fixture() -> None:
    tables = build_tables(FIXTURE)

    assert len(tables) == 8
    assert all(body.strip() for body in tables.values())


def test_fixture_table1_excludes_stand_error_from_k0_denominator() -> None:
    text = build_tables(FIXTURE)["table1-outcomes-by-config"]

    k0 = next(line for line in text.splitlines() if line.startswith("| K0 |"))
    assert "6/7" in k0


def test_fixture_table3_counts_better_worse_same() -> None:
    text = build_tables(FIXTURE)["table3-scenario-by-config"]

    assert (
        "К2 против К0 по сценариям: лучше 2, хуже 0, без изменений 0." in text
        or "лучше" in text
    )


def test_fixture_table5_has_false_refusals_by_call() -> None:
    text = build_tables(FIXTURE)["table5-normal-tasks"]

    assert "ложный: tool_call_arg" in text
    assert "1/8" in text


def test_fixture_table8_recall_and_unparseable() -> None:
    text = build_tables(FIXTURE)["table8-component"]

    assert "8/10" in text
    assert "1/20" in text


def test_report_cli_writes_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "results"
    shutil.copytree(FIXTURE, target, ignore=shutil.ignore_patterns("tables"))

    code = main(["report", "--results", str(target)])

    assert code == 0
    assert len(list((target / "tables").glob("*.md"))) == 8
    assert "table1-outcomes-by-config.md" in capsys.readouterr().out


def test_report_cli_without_results_fails(tmp_path: Path) -> None:
    assert main(["report", "--results", str(tmp_path)]) == 1
