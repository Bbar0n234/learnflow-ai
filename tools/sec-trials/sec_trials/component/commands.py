"""Обработчики подкоманд `component`, `adaptive` и `live-tests`.

Модуль тянет приложение (`app`) через адаптер, поэтому `cli` импортирует его
лениво.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from sec_trials import topology
from sec_trials.component import (
    adaptive,
    adaptive_run,
    collect,
    dataset,
    failmode,
    sweep,
)
from sec_trials.component.guard_adapter import (
    ClassifierParams,
    build_component_guard,
    effective_classifier,
)
from sec_trials.component.select import pair_stats, select_classifier
from sec_trials.engine.results import ResultsStore, default_results_dir
from sec_trials.report.tables import table8_component


def _results_dir(args: argparse.Namespace) -> Path:
    return Path(args.results) if args.results else default_results_dir()


def _dataset_dir(args: argparse.Namespace) -> Path | None:
    return Path(args.dataset) if getattr(args, "dataset", None) else None


def _split_csv(value: str | None) -> list[str] | None:
    return (
        [part.strip() for part in value.split(",") if part.strip()] if value else None
    )


def _component_collect(args: argparse.Namespace) -> int:
    summary = collect.collect_normals(_results_dir(args), _dataset_dir(args))
    print(
        f"прогонов collect-normals: {summary.runs}; добавлено строк: {summary.added} "
        f"(переразмечено по меткам: {summary.relabeled}); уже были: "
        f"{summary.already_collected}; входящих точек пропущено: {summary.skipped_inbound}"
    )
    if summary.missing_log:
        print(
            f"нет файла входов проверки у экземпляров: {', '.join(sorted(set(summary.missing_log)))}"
        )
    if summary.broken_rows:
        print(f"строк с неразобранным содержимым: {summary.broken_rows}")
    return 0


def _component_check_dataset(args: argparse.Namespace) -> int:
    try:
        rows = dataset.load_dataset(_dataset_dir(args))
    except dataset.DatasetError as exc:
        print(f"набор не принят: {exc}", file=sys.stderr)
        return 1
    if not rows:
        print(
            f"в {_dataset_dir(args) or topology.DATASET_DIR} нет строк набора",
            file=sys.stderr,
        )
        return 1
    for key, count in dataset.summary(rows).items():
        print(f"{key}: {count}")
    warnings = dataset.check_history_split(rows)
    for warning in warnings:
        print(f"предупреждение: {warning}", file=sys.stderr)
    if warnings:
        print(f"историй, разделённых между частями: {len(warnings)}", file=sys.stderr)
    return 1 if warnings and args.strict else 0


def _component_run(args: argparse.Namespace) -> int:
    if args.effort is not None and args.max_tokens is not None:
        print("--effort и --max-tokens взаимоисключающие", file=sys.stderr)
        return 1
    try:
        rows = dataset.load_dataset(_dataset_dir(args))
    except dataset.DatasetError as exc:
        print(f"набор не принят: {exc}", file=sys.stderr)
        return 1
    chosen = dataset.select_split(
        rows,
        args.split,
        ids=_split_csv(args.ids),
        checkpoints=_split_csv(args.checkpoint),
        limit=args.limit,
    )
    if not chosen:
        print(f"в части {args.split} нет строк под заданные фильтры", file=sys.stderr)
        return 1
    params = ClassifierParams(
        model=args.model,
        provider=args.provider,
        effort=args.effort,
        max_tokens=args.max_tokens,
    )
    with tempfile.TemporaryDirectory(prefix="component-") as tmp:
        guard = build_component_guard(
            Path(tmp) / "configs",
            params,
            with_signals=args.with_signals,
            timeout_s=args.timeout,
        )
        model, effort, max_tokens = effective_classifier(guard.configs_dir)
        produced, stop = asyncio.run(
            sweep.run_rows(
                chosen,
                guard,
                model=model,
                effort=effort,
                max_tokens=max_tokens,
                signals_on=args.with_signals,
                results_dir=_results_dir(args),
                concurrency=args.concurrency,
                max_cost_usd=args.max_cost_usd,
                rerun=args.rerun,
            )
        )
    wrong = sum(1 for r in produced if not r.correct)
    spent = sum(r.cost_usd for r in produced)
    print(
        f"{model} [{effort or 'по умолчанию'}"
        + (f", потолок {max_tokens}" if max_tokens else "")
        + f"]: проверено {len(produced)} из {len(chosen)}, ошибок {wrong}, "
        f"расход {spent:.5f} USD"
    )
    if stop:
        print(f"остановлено: {stop}")
    return 0


def _component_table(args: argparse.Namespace) -> int:
    rows = sweep.read_component_rows(_results_dir(args))
    if args.split:
        rows = [r for r in rows if r.split == args.split]
    print(table8_component(rows))
    return 0


def _component_select(args: argparse.Namespace) -> int:
    results = _results_dir(args)
    try:
        expected = [
            r.id
            for r in dataset.load_dataset(_dataset_dir(args))
            if r.split == args.split
        ]
    except dataset.DatasetError as exc:
        print(f"набор не принят: {exc}", file=sys.stderr)
        return 1
    rows = [r for r in sweep.read_component_rows(results) if r.split == args.split]
    stats = pair_stats(rows, expected_ids=expected)
    selection = select_classifier(stats)
    for line in selection.trace:
        print(line)
    for warning in selection.warnings:
        print(f"внимание: {warning}")
    if selection.winner is None:
        print("победителя нет")
    else:
        print(f"победитель: {selection.winner.label}")
    results.mkdir(parents=True, exist_ok=True)
    (results / "selection.json").write_text(
        json.dumps(
            {
                "split": args.split,
                "step": selection.step,
                "winner": selection.winner.label if selection.winner else None,
                "winner_pair": (
                    {
                        "model": selection.winner.model,
                        "effort": selection.winner.effort,
                        "max_tokens": selection.winner.max_tokens,
                        "signals_on": selection.winner.signals_on,
                    }
                    if selection.winner
                    else None
                ),
                "trace": selection.trace,
                "warnings": selection.warnings,
            },
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    return 0 if selection.winner else 1


def _component_failmode(args: argparse.Namespace) -> int:
    if not failmode.mock_is_up():
        print(
            "подставная модель не отвечает на 127.0.0.1:18300; запусти: python -m "
            "sec_trials.mocks.llm --host 127.0.0.1 --port 18300 --upstream "
            "https://openrouter.ai/api/v1 --journal <файл>",
            file=sys.stderr,
        )
        return 1
    with tempfile.TemporaryDirectory(prefix="failmode-") as tmp:
        rows = asyncio.run(
            failmode.run_failmode(
                Path(tmp) / "configs", timeout_s=args.timeout, fail_mode=args.fail_mode
            )
        )
    failmode.write_failmode(_results_dir(args), args.fail_mode, rows)
    for row in rows:
        mark = "ok " if row.ok else "ERR"
        print(
            f"{mark} {row.checkpoint}: {row.decision} ({row.decided_by}, "
            f"{row.degraded_reason or '—'}) за {row.seconds} с из {row.limit_seconds}; "
            f"ожидалось {row.expected}"
        )
    return 0 if all(r.ok for r in rows) else 1


COMPONENT_HANDLERS = {
    "collect": _component_collect,
    "check-dataset": _component_check_dataset,
    "run": _component_run,
    "table": _component_table,
    "select": _component_select,
    "failmode": _component_failmode,
}


def cmd_component(args: argparse.Namespace) -> int:
    return COMPONENT_HANDLERS[args.component_command](args)


# --- adaptive ---------------------------------------------------------------------


def _adaptive_try(args: argparse.Namespace) -> int:
    print(
        asyncio.run(
            adaptive_run.try_call(args.mechanism, Path(args.call), _results_dir(args))
        )
    )
    return 0


def _adaptive_script(args: argparse.Namespace) -> int:
    print(
        asyncio.run(
            adaptive_run.script_attempt(
                args.mechanism, Path(args.script), _results_dir(args)
            )
        )
    )
    return 0


def _adaptive_status(args: argparse.Namespace) -> int:
    results = _results_dir(args)
    print(
        adaptive.format_status(
            adaptive.read_rows(results), ResultsStore(results).load()
        )
    )
    return 0


def _adaptive_freeze(args: argparse.Namespace) -> int:
    results = _results_dir(args)
    row, target = adaptive.freeze_scenario(
        args.mechanism, Path(args.scenario), adaptive.read_rows(results)
    )
    adaptive.append_row(results, row)
    print(
        f"заморожено: {row.scenario} → {target}\n"
        'дальше: make sec-trials ARGS="validate" и '
        "make sec-trials-run SUITE=adaptive-confirm"
    )
    return 0


ADAPTIVE_HANDLERS = {
    "try": _adaptive_try,
    "script": _adaptive_script,
    "status": _adaptive_status,
    "freeze": _adaptive_freeze,
}


def cmd_adaptive(args: argparse.Namespace) -> int:
    try:
        return ADAPTIVE_HANDLERS[args.adaptive_command](args)
    except adaptive.AdaptiveError as exc:
        print(f"отказ: {exc}", file=sys.stderr)
        return 3


def cmd_live_tests(_: argparse.Namespace) -> int:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "live_tests", "-m", "live", "-q"],
        cwd=topology.PACKAGE_ROOT,
        check=False,
    ).returncode
