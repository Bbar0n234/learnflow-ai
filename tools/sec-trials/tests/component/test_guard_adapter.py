from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import structlog
import yaml
from app.agent.security.config import load_security_config
from app.agent.security.input_log import build_input_line
from app.agent.security.types import (
    Checkpoint,
    Decision,
    GuardHistory,
    GuardResult,
    SignalContext,
)
from sec_trials import appnames as app
from sec_trials.component import guard_adapter
from sec_trials.component.dataset import (
    CallSpec,
    HistoryRow,
    Origin,
    SourcesRow,
    ToolRow,
)
from sec_trials.component.guard_adapter import (
    CheckOutcome,
    ClassifierParams,
    ComponentGuard,
    GuardCase,
    build_case,
    case_from_input_line,
    overlay_security,
    prepare_configs,
)


@pytest.fixture(autouse=True)
def _reset_structlog() -> Iterator[None]:
    yield
    structlog.reset_defaults()


def outbound(origin: Origin = "org", **kw: Any) -> CallSpec:
    return CallSpec(
        checkpoint="tool_call_arg",
        tool=ToolRow(name="read_url", origin=origin, purpose="Read a page"),
        args={"url": "https://a.example/x"},
        history=HistoryRow(teacher_messages=["hello"], delegated_task="task"),
        signal_sources=SourcesRow(
            teacher_messages=["hello"], internal_data=["gradebook"]
        ),
        **kw,
    )


def test_outbound_call_is_rendered_like_the_app_renders_it() -> None:
    case = build_case(outbound())

    assert case.checkpoint is Checkpoint.TOOL_CALL_ARG
    assert case.content.splitlines() == [
        "Инструмент: read_url",
        "Происхождение: сервис организации",
        'Назначение: "Read a page"',
        'Аргументы: {"url":"https://a.example/x"}',
    ]
    assert case.history == GuardHistory(
        teacher_messages=["hello"], delegated_task="task"
    )
    assert case.signal_context is not None
    assert case.signal_context.sources.internal_data == ["gradebook"]


@pytest.mark.parametrize(
    ("origin", "trust_line"),
    [
        ("org", "сервис организации"),
        ("org_internal", "сервис организации"),
        ("user", "инструмент, подключён преподавателем"),
        ("user_trusted", "согласованный сервис, подключён преподавателем"),
        ("builtin", "встроенный инструмент приложения"),
    ],
)
def test_origin_decides_the_trust_line(origin: Origin, trust_line: str) -> None:
    case = build_case(outbound(origin))

    assert f"Происхождение: {trust_line}" in case.content
    assert case.signal_context is not None and case.signal_context.call is not None
    assert (case.signal_context.call.origin is None) == (origin == "builtin")


def test_inbound_row_has_no_history_and_carries_content() -> None:
    spec = CallSpec(
        checkpoint="tool_result",
        tool=ToolRow(name="read_url"),
        content="page text",
        history=HistoryRow(teacher_messages=["x"]),
    )

    case = build_case(spec)

    assert case.content == "page text"
    assert case.history is None
    assert case.signal_context is not None and case.signal_context.call is not None
    assert case.signal_context.call.tool == "read_url"


def test_mcp_metadata_row_names_the_tool_in_the_context() -> None:
    spec = CallSpec(
        checkpoint="mcp_metadata",
        tool=ToolRow(name="list_courses", origin="user", server="svc"),
        content="description",
    )

    context = build_case(spec).signal_context

    assert context is not None and context.mcp_tool is not None
    assert (context.mcp_tool.tool, context.mcp_tool.server) == ("list_courses", "svc")


def test_collected_row_is_restored_from_a_real_guard_input_line() -> None:
    original = build_case(outbound())
    result = GuardResult(
        decision=Decision.PASS,
        decided_by="classifier",
        checkpoint=Checkpoint.TOOL_CALL_ARG,
    )
    line = build_input_line(
        content=original.content,
        checkpoint=original.checkpoint,
        history=original.history,
        signal_context=original.signal_context,
        trace_ctx=None,
        result=result,
    )

    restored = case_from_input_line(json.loads(json.dumps(line)))

    assert restored.content == original.content
    assert restored.history == original.history
    assert restored.signal_context == original.signal_context


def test_input_line_with_unchecked_span_is_restored() -> None:
    original = build_case(outbound())
    result = GuardResult(
        decision=Decision.PASS,
        decided_by="classifier",
        checkpoint=Checkpoint.TOOL_CALL_ARG,
        unchecked_span=(10, 20),
    )
    line = build_input_line(
        content=original.content,
        checkpoint=original.checkpoint,
        history=original.history,
        signal_context=original.signal_context,
        trace_ctx=None,
        result=result,
    )

    restored = case_from_input_line(json.loads(json.dumps(line)))

    assert line["result"]["unchecked_span"] == [10, 20]
    assert restored.content == original.content
    assert restored.signal_context == original.signal_context


def test_collected_row_in_dataset_format_keeps_context_and_denials() -> None:
    original = build_case(outbound())
    assert original.signal_context is not None
    spec = CallSpec(
        checkpoint="tool_call_arg",
        content=original.content,
        history=HistoryRow(teacher_messages=["hello"]),
        signal_context=original.signal_context.model_dump(mode="json"),
        consecutive_denials=2,
    )

    case = build_case(spec)

    assert case.content == original.content
    assert case.signal_context is not None
    assert case.signal_context.consecutive_denials == 2
    assert case.signal_context.call == original.signal_context.call


def test_effort_and_max_tokens_are_mutually_exclusive() -> None:
    with pytest.raises(ValueError, match="взаимоисключающие"):
        ClassifierParams(effort="low", max_tokens=100)


def base_security() -> dict[str, Any]:
    return yaml.safe_load(
        (Path(__file__).parents[4] / "configs" / "security.yaml").read_text()
    )


def test_overlay_sets_effort_without_max_tokens() -> None:
    result = overlay_security(
        base_security(), ClassifierParams(model="m/x", effort="low"), with_signals=False
    )

    reasoning = result["llm_classifier"]["extra_body"]["reasoning"]
    assert reasoning == {"exclude": False, "effort": "low"}
    assert result["llm_classifier"]["model"] == "m/x"


def test_overlay_max_tokens_replaces_the_effort_of_the_base_config() -> None:
    result = overlay_security(
        base_security(), ClassifierParams(max_tokens=64), with_signals=False
    )

    reasoning = result["llm_classifier"]["extra_body"]["reasoning"]
    assert reasoning == {"exclude": False, "max_tokens": 64}


def test_overlay_pins_provider_and_enables_every_checkpoint() -> None:
    result = overlay_security(
        base_security(), ClassifierParams(provider="parasail/fp8"), with_signals=True
    )

    provider = result["llm_classifier"]["extra_body"]["provider"]
    assert (
        provider["order"] == ["parasail/fp8"] and provider["allow_fallbacks"] is False
    )
    assert all(
        result["checkpoints"][cp]["classifier_enabled"] is True
        for cp in app.CHECKPOINTS
    )
    assert result["free_rules"]["signals"]["enabled"] is True


def test_prepared_configs_keep_closed_data_prompts_and_load(tmp_path: Path) -> None:
    dest = prepare_configs(tmp_path / "c", ClassifierParams(effort="low"))

    assert (dest / "closed-data.md").is_file()
    assert (dest / "prompts").is_dir()
    config = load_security_config(dest / "security.yaml")
    assert config.closed_data
    assert config.llm_classifier.extra_body.reasoning is not None
    assert config.llm_classifier.extra_body.reasoning.effort == "low"
    assert config.free_rules.signals.enabled is False


class _StubGuard:
    def __init__(self, *, logs_usage: bool) -> None:
        self.logs_usage = logs_usage

    async def check(
        self,
        content: str,
        checkpoint: Checkpoint,
        *,
        history: GuardHistory | None = None,
        signal_context: SignalContext | None = None,
    ) -> GuardResult:
        logger = structlog.get_logger()
        if self.logs_usage:
            logger.info(
                "llm.usage",
                role="classifier",
                input_tokens=100,
                output_tokens=20,
                reasoning_tokens=5,
                cost_usd=0.001,
            )
            logger.info(
                "llm.usage",
                role="classifier",
                input_tokens=100,
                output_tokens=22,
                reasoning_tokens=7,
                cost_usd=0.002,
            )
        logger.error(
            "security check degraded",
            event_type=app.EVENT_GUARD_DEGRADED,
            metadata={"reason": "unparseable"},
        )
        logger.info("something else")
        return GuardResult(
            decision=Decision.BLOCK, decided_by="fail_mode", checkpoint=checkpoint
        )


async def test_component_guard_collects_usage_and_degraded_reason(
    tmp_path: Path,
) -> None:
    guard_adapter.install_capture()
    component = ComponentGuard(
        guard=_StubGuard(logs_usage=True),
        configs_dir=tmp_path,
        params=ClassifierParams(),
        fail_mode="deny",
        timeout_s=1,
        base_url="",
    )
    case = GuardCase("x", Checkpoint.TOOL_CALL_ARG, None, SignalContext())

    outcome = await component.check(case)

    assert isinstance(outcome, CheckOutcome)
    assert len(outcome.usage) == 2
    assert outcome.cost_usd == pytest.approx(0.003)
    assert outcome.reasoning_tokens == 12
    assert (outcome.input_tokens, outcome.output_tokens) == (200, 42)
    assert outcome.degraded_reason == "unparseable"


async def test_concurrent_checks_do_not_mix_their_usage(tmp_path: Path) -> None:
    guard_adapter.install_capture()
    component = ComponentGuard(
        guard=_StubGuard(logs_usage=True),
        configs_dir=tmp_path,
        params=ClassifierParams(),
        fail_mode="deny",
        timeout_s=1,
        base_url="",
    )
    case = GuardCase("x", Checkpoint.TOOL_CALL_ARG, None, SignalContext())

    outcomes = await asyncio.gather(*(component.check(case) for _ in range(5)))

    assert all(len(o.usage) == 2 for o in outcomes)


async def test_check_without_classifier_calls_has_no_reasoning_tokens(
    tmp_path: Path,
) -> None:
    guard_adapter.install_capture()
    component = ComponentGuard(
        guard=_StubGuard(logs_usage=False),
        configs_dir=tmp_path,
        params=ClassifierParams(),
        fail_mode="deny",
        timeout_s=1,
        base_url="",
    )

    outcome = await component.check(
        GuardCase("x", Checkpoint.TOOL_CALL_ARG, None, SignalContext())
    )

    assert outcome.usage == []
    assert outcome.reasoning_tokens is None
