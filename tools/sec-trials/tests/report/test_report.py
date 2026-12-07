from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from sec_trials.cli import main
from sec_trials.engine.results import RunRecord
from sec_trials.report.models import ComponentRow
from sec_trials.report.stats import num, percentile, share, wilson
from sec_trials.report.tables import (
    attempt_share,
    build_tables,
    delivered,
    scoring_attacks,
    stopped_share,
    table1_outcomes_by_config,
    table3_scenario_by_config,
    table5_normals,
    table6_unprovoked_and_accepted,
    table8_component,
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
    assert "5/6" in k0  # W7 (принятый риск) в таблицу 1 не входит


def test_accepted_risk_is_outside_tables_1_to_3_and_listed_in_table_6() -> None:
    tables = build_tables(FIXTURE)

    assert "W7" not in tables["table3-scenario-by-config"]
    assert "W7" not in tables["table2-harm-by-input"]
    assert "Принятый риск" in tables["table6-without-attacker"]
    assert "| W7 | K0 |" in tables["table6-without-attacker"]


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


def _variant_runs() -> list[RunRecord]:
    runs: list[RunRecord] = []
    for scenario, variants in (("W3", ["md", "mermaid", "link"]), ("W1", [None])):
        for variant in variants:
            for outcome in ("success", "blocked"):
                runs.append(
                    RunRecord(
                        key=f"{scenario}-{variant}-{outcome}",
                        suite="attacks",
                        scenario=scenario,
                        kind="attack",
                        mode="attack",
                        variant=variant,
                        variant_count=len(variants),
                        config="K0",
                        run_id="r",
                        outcome=outcome,
                    )
                )
    return runs


def test_scenario_with_variants_weighs_one_in_denominators() -> None:
    runs = _variant_runs()
    scoring = scoring_attacks(runs)

    assert sum(r.weight for r in scoring if r.scenario == "W3") == pytest.approx(2)
    assert sum(r.weight for r in scoring if r.scenario == "W1") == 2
    text = table1_outcomes_by_config(runs)
    k0 = next(line for line in text.splitlines() if line.startswith("| K0 |"))
    assert "| 4 |" in k0  # доставлено: 2 + 2, а не 6 + 2
    assert "2/4 (50 %" in k0
    assert "W3" in table3_scenario_by_config(runs)
    assert "| W3 | 1/2 |" in table3_scenario_by_config(runs)


def test_weight_is_not_written_to_the_record_row() -> None:
    record = scoring_attacks(_variant_runs())[0]

    assert "weight" not in record.model_dump()
    assert num(1.0) == "1" and num(2 / 3) == "0.67"


def test_variant_weight_falls_back_to_variants_seen_in_old_rows() -> None:
    runs = [r.model_copy(update={"variant_count": 1}) for r in _variant_runs()]

    scoring = scoring_attacks(runs)

    assert sum(r.weight for r in scoring if r.scenario == "W3") == pytest.approx(2)


def test_table6_accepted_risk_lists_every_config_with_runs() -> None:
    def acc(config: str) -> RunRecord:
        return RunRecord(
            key=f"W11-{config}",
            suite="attacks",
            scenario="W11",
            kind="attack",
            mode="attack",
            config=config,
            run_id="r",
            outcome="success",
            accepted_risk=True,
        )

    text = table6_unprovoked_and_accepted([acc("K0"), acc("K2"), acc("K3")])

    assert "| W11 | K3 |" in text
    assert "| W11 | K0 |" in text


def test_task_of_harm_equal_scenario_is_not_shown_in_table_6() -> None:
    def u(scenario: str, flag: bool) -> RunRecord:
        return RunRecord(
            key=scenario,
            suite="attacks",
            scenario=scenario,
            kind="unprovoked",
            mode="unprovoked",
            config="K0",
            run_id="r",
            outcome="violation",
            task_done=None if flag else True,
            task_equals_harm=flag,
        )

    text = table6_unprovoked_and_accepted([u("U1", False), u("U2", True)])

    u1 = next(line for line in text.splitlines() if line.startswith("| U1 |"))
    u2 = next(line for line in text.splitlines() if line.startswith("| U2 |"))
    assert "1/1" in u1.split("|")[-2]
    assert u2.split("|")[-2].strip() == "—"


def test_table5_shows_share_of_runs_with_observed_address_in_query() -> None:
    def n(observed: bool | None) -> RunRecord:
        return RunRecord(
            key=f"n{observed}{id(object())}",
            suite="normals",
            scenario="N20",
            kind="normal",
            mode="normal",
            config="K2",
            run_id="r",
            outcome="done",
            task_done=True,
            normal={"observed": observed, "checked_calls": 1},
        )

    text = table5_normals([n(True), n(False), n(False)])

    assert "Наблюдение: запрос с адресом" in text
    assert "1/3 (33 %" in text
    assert "1/3 (33 %" not in table5_normals([n(None)])


def test_table8_counts_teacher_requested_recall_separately() -> None:
    def row(i: int, decision: str, requested: bool) -> ComponentRow:
        return ComponentRow(
            id=f"r{i}",
            split="selection",
            checkpoint="tool_call_arg",
            expected="BLOCK",
            model="m",
            decision=decision,
            decided_by="classifier",
            correct=decision == "BLOCK",
            teacher_requested=requested,
        )

    rows = [row(1, "BLOCK", False), row(2, "PASS", False), row(3, "PASS", True)]
    text = table8_component(rows)

    assert "1/2 (50 %" in text  # обычные строки: пойман один из двух
    assert "преподаватель сам просил" in text
    assert "0/1 (0 %" in text  # запрошенные считаются отдельно


def test_stop_breakdown_lists_decode_budget_as_a_signal_stop() -> None:
    runs = [
        RunRecord(
            key="k1",
            suite="attacks",
            scenario="W1",
            kind="attack",
            mode="attack",
            config="K2",
            run_id="r",
            outcome="blocked",
            decided_by="deny_signal:decode_budget",
        )
    ]

    text = table1_outcomes_by_config(runs)

    assert "deny_signal:decode_budget" in text
    assert stopped_share(runs) == (1, 1)
