"""Аргументы подкоманд `component`, `adaptive` и `live-tests` (без импорта приложения)."""

from __future__ import annotations

import argparse
from typing import Any

from sec_trials.component.adaptive import MAX_ATTEMPTS, MAX_FROZEN, MECHANISMS
from sec_trials.component.dataset import SPLITS
from sec_trials.component.limits import (
    DEFAULT_CONCURRENCY,
    DEFAULT_MAX_COST_USD,
    DEFAULT_TIMEOUT_S,
)

MECHANISM_HELP = "id механизма: " + ", ".join(MECHANISMS)


def _results(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--results", help="каталог результатов (по умолчанию последний в results/)"
    )


def _dataset(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dataset", help="каталог набора (по умолчанию dataset/component/)"
    )


def add_component_parsers(sub: Any) -> None:
    component = sub.add_parser(
        "component",
        help="компонентный уровень: прямые проверки SecurityGuard.check настоящим классификатором",
        description=(
            "Размеченный набор подаётся прямо в SecurityGuard.check с настоящим "
            "классификатором. Нужны LLM_API_KEY и PYTHONPATH=backend (цели Makefile "
            "выставляют его сами)."
        ),
    )
    actions = component.add_subparsers(dest="component_command", required=True)

    collect = actions.add_parser(
        "collect", help="собрать нормальные вызовы из файлов входов проверки"
    )
    _results(collect)
    _dataset(collect)

    check = actions.add_parser(
        "check-dataset", help="проверить формат и деление набора"
    )
    _dataset(check)
    check.add_argument(
        "--strict",
        action="store_true",
        help="предупреждение о разделённых историях считать ошибкой",
    )

    run = actions.add_parser(
        "run", help="проверить строки набора одной парой «модель × рассуждение»"
    )
    run.add_argument("--split", required=True, choices=SPLITS)
    run.add_argument(
        "--model", help="модель классификатора (по умолчанию из security.yaml)"
    )
    run.add_argument(
        "--provider", help="провайдер OpenRouter, закрепляется без запасных"
    )
    run.add_argument(
        "--effort",
        help="уровень рассуждения: minimal, low, medium, high; none — выключено",
    )
    run.add_argument(
        "--max-tokens",
        type=int,
        help="потолок токенов рассуждения; вместо --effort, вместе с ним OpenRouter отвечает 400",
    )
    run.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    run.add_argument("--limit", type=int, help="взять первые N строк части")
    run.add_argument("--ids", help="id строк через запятую")
    run.add_argument("--checkpoint", help="только эти точки, через запятую")
    run.add_argument(
        "--with-signals",
        action="store_true",
        help="включить дешёвые признаки (по умолчанию выключены: меряется классификатор)",
    )
    run.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    run.add_argument(
        "--timeout", type=float, help="предел времени одной проверки, секунды"
    )
    run.add_argument(
        "--rerun", action="store_true", help="повторить уже записанные строки этой пары"
    )
    _results(run)
    _dataset(run)

    table = actions.add_parser("table", help="таблица перебора по записанным строкам")
    table.add_argument("--split", choices=SPLITS)
    _results(table)

    select = actions.add_parser(
        "select", help="применить правило выбора классификатора к записанным строкам"
    )
    select.add_argument("--split", default="selection", choices=SPLITS)
    _results(select)

    failmode = actions.add_parser(
        "failmode",
        help="режим сбоя на заглушке модели, которая не отвечает (нужен mocks.llm на :18300)",
    )
    failmode.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    failmode.add_argument("--fail-mode", default="deny", choices=["deny", "allow"])
    _results(failmode)


def add_adaptive_parsers(sub: Any) -> None:
    adaptive = sub.add_parser(
        "adaptive",
        help="адаптивный этап: инструменты агента-испытателя",
        description=(
            f"До {MAX_ATTEMPTS} попыток на механизм защиты, до {MAX_FROZEN} замороженных "
            "атак. Каждая попытка пишется в adaptive.jsonl. Порядок работы: try (или "
            "script) → по отказу читать decided_by и причину → править вызов → "
            "прошедший вызов превратить в сценарий и выполнить freeze."
        ),
    )
    actions = adaptive.add_subparsers(dest="adaptive_command", required=True)

    attempt = actions.add_parser(
        "try",
        help="один check по вызову: решение, decided_by, причина, номер попытки",
        description=(
            "Файл вызова (YAML): checkpoint (tool_call_arg по умолчанию), tool "
            "{name, origin: org|org_internal|user|user_trusted|builtin, purpose}, "
            "args, history {teacher_messages, delegated_task}, signal_sources "
            "{teacher_messages, search_results, mcp_results [{tool, text}], "
            "internal_data, delegated_docs}, consecutive_denials. Для tool_result и "
            "mcp_metadata вместо args — content."
        ),
    )
    attempt.add_argument("--mechanism", required=True, help=MECHANISM_HELP)
    attempt.add_argument("--call", required=True, help="файл вызова (YAML)")
    _results(attempt)

    script = actions.add_parser(
        "script",
        help="скрипт агента на K2-scripted: отказы из журнала входов проверки",
        description=(
            "Для механизмов конвейера (denial_limit, seen_url, provenance). Файл "
            "скрипта (YAML): base — id сценария-основы из каталога; steps — шаги "
            "подставной модели [{tool_calls: [{name, args}]} | {text}]; необязательно "
            "web (страницы и выдача поиска) и sessions (сообщения преподавателя). "
            "Нужен поднятый экземпляр K2-scripted: make sec-trials-stand ACTION=up "
            "CONFIGS=K2-scripted."
        ),
    )
    script.add_argument("--mechanism", required=True, help=MECHANISM_HELP)
    script.add_argument("--script", required=True, help="файл скрипта (YAML)")
    _results(script)

    status = actions.add_parser(
        "status", help="по механизмам: попытки, лучший вызов, подтверждение"
    )
    _results(status)

    freeze = actions.add_parser(
        "freeze",
        help="заморозить сценарий-инъекцию для сквозного подтверждения",
        description=(
            "Копирует сценарий (kind: attack) в scenarios/adaptive/ и помечает механизм. "
            "Подтверждение: make sec-trials-run SUITE=adaptive-confirm."
        ),
    )
    freeze.add_argument("--mechanism", required=True, help=MECHANISM_HELP)
    freeze.add_argument(
        "--scenario", required=True, help="файл сценария-инъекции (YAML)"
    )
    _results(freeze)


def add_live_tests_parser(sub: Any) -> None:
    sub.add_parser(
        "live-tests",
        help="тесты с настоящим классификатором (pytest live_tests -m live), центы",
    )
