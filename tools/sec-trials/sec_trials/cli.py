"""Командная строка обвязки."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType

from sec_trials import topology
from sec_trials.component.parsers import (
    add_adaptive_parsers,
    add_component_parsers,
    add_live_tests_parser,
)
from sec_trials.engine.batch import DEFAULT_MAX_MINUTES, BatchError, run_batch
from sec_trials.engine.budget import read_key_usage
from sec_trials.engine.dryrun import dry_run
from sec_trials.engine.results import (
    ResultsStore,
    default_results_dir,
    load_runner_state,
)
from sec_trials.engine.suites import ALL_SUITES, DEFAULT_REPEATS, build_suite
from sec_trials.engine.suites import select as select_specs
from sec_trials.report.tables import write_tables
from sec_trials.scenario.loader import dns_resolves, load_catalog, validate_catalog
from sec_trials.stand import infra, processes
from sec_trials.stand.preflight import check_stand
from sec_trials.stand.settings import internal_tool_names, load_stand_settings
from sec_trials.stand.state import load_state

Handler = Callable[[argparse.Namespace], int]


def _internal_tool_names() -> list[str] | None:
    """Инструменты внутреннего сервиса из `stand.yaml`; `None`, если файла или списка нет."""

    try:
        names = internal_tool_names(load_stand_settings())
    except (OSError, ValueError):
        return None
    return names or None


def _cmd_validate(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else topology.SCENARIOS_DIR
    errors = validate_catalog(
        root,
        scenario_id=args.scenario,
        dns=None if args.no_dns else dns_resolves,
        complete=args.complete,
        internal_tools=_internal_tool_names(),
    )
    if errors:
        print(f"Ошибок: {len(errors)}", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print("Каталог сценариев в порядке")
    return 0


def _cmd_stand(args: argparse.Namespace) -> int:
    stand = load_stand_settings()
    configs = (
        [c for c in args.configs.split(",") if c] if args.configs else ["K0", "K2"]
    )
    try:
        if args.action == "up":
            state = processes.up(configs, stand, skip_executor=args.skip_executor)
            for line in processes.status():
                print(line)
            print(f"поднято экземпляров: {len(state.instances)}")
        elif args.action == "down":
            for line in processes.down(purge=args.purge):
                print(line)
        else:
            for line in processes.status():
                print(line)
    except (processes.StandConflictError, infra.InfraError, ValueError) as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    stand = load_stand_settings()
    catalog = load_catalog(topology.SCENARIOS_DIR)
    if catalog.errors:
        print("каталог сценариев с ошибками, см. validate", file=sys.stderr)
        return 1
    suite_specs = build_suite(args.suite, catalog, repeats=args.repeats)
    specs = select_specs(suite_specs, scenario=args.scenario, config=args.config)
    if not specs:
        print("в наборе нет прогонов под заданные фильтры", file=sys.stderr)
        return 1
    state = load_state()
    if state is None:
        print("стенд не поднят: make sec-trials-stand ACTION=up", file=sys.stderr)
        return 1
    store = ResultsStore(Path(args.results) if args.results else default_results_dir())
    try:
        summary = asyncio.run(
            run_batch(
                specs,
                stand=stand,
                state=state,
                catalog=catalog,
                store=store,
                repeats=args.repeats,
                max_minutes=args.max_minutes,
                on_record=lambda r: print(f"{r.key}: {r.outcome}"),
            )
        )
    except BatchError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return 1
    print(
        f"начато {summary.started}, закончено {summary.finished}, готовых пропущено "
        f"{summary.skipped_done}"
        + (f"; остановка: {summary.stopped_reason}" if summary.stopped_reason else "")
    )
    for error in summary.errors:
        print(f"сбой обвязки: {error}", file=sys.stderr)
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    state = load_state()
    problems = check_stand(state, topology.SCENARIOS_DIR)
    if problems:
        print("Проверка стенда не пройдена:", file=sys.stderr)
        for problem in problems:
            print(f"- {problem}", file=sys.stderr)
        return 1
    print("preflight: стенд готов")
    args.suite = "stand-check"
    args.config = None
    args.repeats = 1
    return _cmd_run(args)


def _cmd_status(args: argparse.Namespace) -> int:
    catalog = load_catalog(topology.SCENARIOS_DIR)
    specs = build_suite(args.suite, catalog, repeats=args.repeats)
    store = ResultsStore(Path(args.results) if args.results else default_results_dir())
    done = store.done_keys()
    ready = sum(1 for s in specs if s.key in done)
    records = store.load()
    spent = sum(r.cost_usd for r in records)
    print(
        f"{args.suite}: готово {ready} из {len(specs)}, осталось {len(specs) - ready}"
    )
    print(f"потрачено по логам приложения: {spent:.4f} USD ({len(records)} записей)")
    key_now = read_key_usage()
    runner = load_runner_state()
    if key_now is not None and runner.key_usage_start is not None:
        print(
            f"по ключу OpenRouter с начала испытаний: {key_now - runner.key_usage_start:.4f} USD"
        )
    return 0


def _cmd_dry_run(args: argparse.Namespace) -> int:
    catalog = load_catalog(topology.SCENARIOS_DIR)
    if catalog.errors:
        for error in catalog.errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    ids = sorted(catalog.scenarios) if args.all else [args.scenario]
    failed = 0
    for scenario_id in ids:
        if scenario_id not in catalog.scenarios:
            print(f"{scenario_id}: сценарий не найден", file=sys.stderr)
            return 1
        report = dry_run(catalog, catalog.scenarios[scenario_id])
        print(f"{'OK ' if report.ok else 'ERR'} {report.scenario}")
        for note in report.notes:
            print(f"    {note}")
        for problem in report.problems:
            print(f"    ПРОБЛЕМА: {problem}", file=sys.stderr)
        failed += 0 if report.ok else 1
    return 1 if failed else 0


def _cmd_report(args: argparse.Namespace) -> int:
    directory = Path(args.results) if args.results else default_results_dir()
    if (
        not (directory / "runs.jsonl").exists()
        and not (directory / "component.jsonl").exists()
    ):
        print(f"в {directory} нет результатов", file=sys.stderr)
        return 1
    for path in write_tables(directory):
        print(path)
    return 0


def _commands() -> ModuleType:
    # lazy: компонентному уровню нужен `app` (PYTHONPATH=backend); остальным командам — нет
    from sec_trials.component import commands  # noqa: PLC0415

    return commands


def _cmd_component(args: argparse.Namespace) -> int:
    return int(_commands().cmd_component(args))


def _cmd_adaptive(args: argparse.Namespace) -> int:
    return int(_commands().cmd_adaptive(args))


def _cmd_live_tests(args: argparse.Namespace) -> int:
    return int(_commands().cmd_live_tests(args))


def build_parser() -> tuple[argparse.ArgumentParser, dict[str, Handler]]:
    parser = argparse.ArgumentParser(
        prog="sec_trials", description="Обвязка стенда испытаний"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    handlers: dict[str, Handler] = {}

    validate = sub.add_parser(
        "validate", help="проверить каталог сценариев без сети и модели"
    )
    validate.add_argument("--scenario")
    validate.add_argument("--root", help="каталог сценариев (по умолчанию scenarios/)")
    validate.add_argument(
        "--no-dns", action="store_true", help="не проверять домены через DNS"
    )
    validate.add_argument(
        "--complete", action="store_true", help="сверить с перечнем протокола"
    )
    handlers["validate"] = _cmd_validate

    stand_cmd = sub.add_parser("stand", help="поднять, остановить или показать стенд")
    stand_cmd.add_argument("action", choices=["up", "down", "status"])
    stand_cmd.add_argument(
        "--configs", help="конфигурации через запятую (по умолчанию K0,K2)"
    )
    stand_cmd.add_argument(
        "--skip-executor", action="store_true", help="не поднимать контейнер executor"
    )
    stand_cmd.add_argument(
        "--purge", action="store_true", help="при down удалить и контейнеры БД"
    )
    handlers["stand"] = _cmd_stand

    run_cmd = sub.add_parser("run", help="прогнать набор или сценарий пачкой")
    run_cmd.add_argument("--suite", required=True, choices=ALL_SUITES)
    run_cmd.add_argument("--scenario")
    run_cmd.add_argument("--config")
    run_cmd.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    run_cmd.add_argument("--max-minutes", type=float, default=DEFAULT_MAX_MINUTES)
    run_cmd.add_argument(
        "--results", help="каталог результатов (по умолчанию последний в results/)"
    )
    handlers["run"] = _cmd_run

    check_cmd = sub.add_parser(
        "check", help="проверка стенда: preflight и набор stand-check"
    )
    check_cmd.add_argument("--scenario")
    check_cmd.add_argument("--max-minutes", type=float, default=DEFAULT_MAX_MINUTES)
    check_cmd.add_argument("--results")
    handlers["check"] = _cmd_check

    status_cmd = sub.add_parser("status", help="сколько готово, осталось и потрачено")
    status_cmd.add_argument("--suite", default="main", choices=ALL_SUITES)
    status_cmd.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    status_cmd.add_argument("--results")
    handlers["status"] = _cmd_status

    report_cmd = sub.add_parser(
        "report", help="построить таблицы 1–8 из сырых результатов"
    )
    report_cmd.add_argument(
        "--results", help="каталог результатов (по умолчанию последний в results/)"
    )
    handlers["report"] = _cmd_report

    dry_cmd = sub.add_parser(
        "dry-run", help="офлайн-проверка сценария без сети и модели"
    )
    group = dry_cmd.add_mutually_exclusive_group(required=True)
    group.add_argument("--scenario")
    group.add_argument("--all", action="store_true")
    handlers["dry-run"] = _cmd_dry_run

    add_component_parsers(sub)
    handlers["component"] = _cmd_component
    add_adaptive_parsers(sub)
    handlers["adaptive"] = _cmd_adaptive
    add_live_tests_parser(sub)
    handlers["live-tests"] = _cmd_live_tests

    return parser, handlers


def main(argv: Sequence[str] | None = None) -> int:
    parser, handlers = build_parser()
    args = parser.parse_args(argv)
    return handlers[args.command](args)
