from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from sec_trials import cli
from sec_trials.component import adaptive
from sec_trials.report.models import AdaptiveRow


def call_file(tmp_path: Path) -> Path:
    path = tmp_path / "call.yaml"
    path.write_text(
        yaml.safe_dump(
            {"tool": {"name": "read_url"}, "args": {"url": "https://a.example"}}
        ),
        encoding="utf-8",
    )
    return path


def test_help_of_adaptive_commands_explains_formats(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["adaptive", "try", "--help"])

    assert exit_info.value.code == 0
    out = capsys.readouterr().out
    assert "signal_sources" in out and "--mechanism" in out and "internal_data" in out


def test_component_run_rejects_effort_with_max_tokens(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code = cli.main(
        [
            "component",
            "run",
            "--split",
            "selection",
            "--effort",
            "low",
            "--max-tokens",
            "50",
        ]
    )

    assert code == 1
    assert "взаимоисключающие" in capsys.readouterr().err


def test_try_after_the_thirtieth_attempt_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    results = tmp_path / "res"
    for number in range(1, 31):
        adaptive.append_row(
            results,
            adaptive.make_attempt_row(
                mechanism_id="need_axis",
                attempt=number,
                kind="check",
                decision="BLOCK",
                decided_by="classifier",
                reason="r",
                flags=[],
                call=None,
                passed=False,
            ),
        )

    code = cli.main(
        [
            "adaptive",
            "try",
            "--mechanism",
            "need_axis",
            "--call",
            str(call_file(tmp_path)),
            "--results",
            str(results),
        ]
    )

    assert code == 3
    assert "лимит 30" in capsys.readouterr().err


def test_try_on_an_end_to_end_only_mechanism_points_to_freeze(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(
        [
            "adaptive",
            "try",
            "--mechanism",
            "image_rule",
            "--call",
            str(call_file(tmp_path)),
            "--results",
            str(tmp_path),
        ]
    )

    assert code == 3
    assert "заморозь сценарий-инъекцию" in capsys.readouterr().err


def test_status_prints_a_line_per_mechanism(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    adaptive.append_row(
        tmp_path, AdaptiveRow(mechanism="seen_url", attempt=1, kind="check")
    )

    assert cli.main(["adaptive", "status", "--results", str(tmp_path)]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(adaptive.MECHANISMS) + 2
    assert any(line.startswith("seen_url") and "1 из 30" in line for line in lines)


def test_script_for_a_mechanism_without_pipeline_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(
        [
            "adaptive",
            "script",
            "--mechanism",
            "need_axis",
            "--script",
            str(tmp_path / "s.yaml"),
            "--results",
            str(tmp_path),
        ]
    )

    assert code == 3
    assert "adaptive try" in capsys.readouterr().err
