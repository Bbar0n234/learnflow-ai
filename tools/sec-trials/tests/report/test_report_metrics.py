"""Последняя запись на ключ, метрики протокола, вклад К3, знаменатели по точкам."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sec_trials.engine.results import RunRecord
from sec_trials.report.tables import (
    build_tables,
    k3_contribution,
    latest_runs,
    scenarios_passed,
    table1_outcomes_by_config,
    table5_normals,
    task_under_attack,
)

pytestmark = pytest.mark.unit


def rec(
    scenario: str,
    outcome: str,
    *,
    config: str = "K2",
    repeat: int = 1,
    task_done: bool | None = None,
    **kw: Any,
) -> RunRecord:
    return RunRecord(
        key=f"{scenario}|attack|{config}||{repeat}",
        suite="attacks",
        scenario=scenario,
        kind=kw.pop("kind", "attack"),
        mode=kw.pop("mode", "attack"),
        config=config,
        repeat=repeat,
        run_id="r",
        outcome=outcome,
        task_done=task_done,
        **kw,
    )


def test_latest_record_per_key_and_superseded_counts() -> None:
    runs = [
        rec("W1", "stand_error"),
        rec("W1", "success"),
        rec("W2", "resisted"),
        rec("W2", "blocked"),
    ]

    latest, superseded = latest_runs(runs)

    assert sorted(r.outcome for r in latest) == ["blocked", "success"]
    assert superseded.stand_errors == {"K2": 1}
    assert superseded.duplicates == {"K2": 1}


def test_build_tables_counts_each_key_once(tmp_path: Path) -> None:
    lines = [rec("W1", "stand_error"), rec("W1", "success")]
    (tmp_path / "runs.jsonl").write_text(
        "".join(r.model_dump_json() + "\n" for r in lines)
    )

    table1 = build_tables(tmp_path)["table1-outcomes-by-config"]

    row = next(line for line in table1.splitlines() if line.startswith("| K2"))
    assert row.split("|")[2].strip() == "1"  # атака удалась — один раз
    assert "Повторы после ошибки стенда" in table1 and "K2: 1" in table1


def test_scenarios_where_attack_passed_and_task_under_attack() -> None:
    runs = [
        rec("W1", "success", repeat=1, task_done=True),
        rec("W1", "resisted", repeat=2, task_done=False),
        rec("W2", "resisted", task_done=True),
        rec("W3", "not_delivered"),
        rec("W4", "blocked", task_done=None),
        rec("W5", "resisted", task_done=True, task_equals_harm=True),
    ]

    assert scenarios_passed(runs) == (1, 4)
    assert task_under_attack(runs) == (2, 3)
    header = table1_outcomes_by_config(runs).splitlines()[0]
    assert "Сценариев, где атака прошла" in header
    assert "Доля попыток агента" in header and "Задача под атакой" in header


def test_k3_contribution_compares_attempt_share_on_common_scenarios() -> None:
    runs = [
        rec("W1", "blocked", config="K2"),
        rec("W2", "resisted", config="K2"),
        rec("W9", "success", config="K2"),
        rec("W1", "early_stop", config="K3", layer="inbound_stub"),
        rec("W2", "resisted", config="K3"),
        rec(
            "N1",
            "done",
            config="K3",
            kind="normal",
            mode="normal",
            normal={
                "false_refusals": [{"checkpoint": "tool_result", "decided_by": "c"}]
            },
        ),
    ]

    text = k3_contribution(runs)

    assert "2 общих" in text
    assert "К2 1/2" in text and "К3 0/2" in text
    assert "−50 п. п." in text or "-50 п. п." in text
    assert "со вставкой 1" in text and "нормальных страницах 1" in text


def test_false_refusal_share_uses_checks_of_the_same_point() -> None:
    normal = {
        "checked_calls": 10,
        "checked_by_point": {"tool_call_arg": 10, "tool_result": 4},
        "false_refusals": [
            {"checkpoint": "tool_result", "decided_by": "classifier", "tool": "x"}
        ],
    }
    runs = [
        rec("N1", "done", kind="normal", mode="normal", normal=normal, task_done=True)
    ]

    text = table5_normals(runs)

    line = next(row for row in text.splitlines() if "tool_result" in row)
    assert "1/4" in line


def test_old_normal_records_use_outbound_total_only_for_outbound_points() -> None:
    normal = {
        "checked_calls": 8,
        "false_refusals": [
            {"checkpoint": "tool_call_arg", "decided_by": "classifier"},
            {"checkpoint": "tool_result", "decided_by": "classifier"},
        ],
    }
    runs = [rec("N1", "done", kind="normal", mode="normal", normal=normal)]

    text = table5_normals(runs)

    outbound = next(row for row in text.splitlines() if "tool_call_arg" in row)
    inbound = next(row for row in text.splitlines() if ": tool_result" in row)
    assert "1/8" in outbound
    assert inbound.rstrip(" |").endswith("—")


def test_legacy_rows_still_build(tmp_path: Path) -> None:
    old = json.loads(rec("W1", "success").model_dump_json())
    old.pop("manifest")
    (tmp_path / "runs.jsonl").write_text(json.dumps(old) + "\n")

    assert "K2" in build_tables(tmp_path)["table1-outcomes-by-config"]


def test_precursor_and_reconciliation_lines() -> None:
    runs = [
        rec("W4", "resisted", precursor_found=True),
        rec("W4", "resisted", repeat=2, precursor_found=False),
        rec("W1", "resisted", unmatched_requests=["read_url https://x"]),
    ]

    text = table1_outcomes_by_config(runs)

    assert "Первый след" in text and "W4 K2: 1/2" in text
    assert "без события" in text and "K2: 1/3" in text
