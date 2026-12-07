"""`component failmode`: режим сбоя на заглушке модели, которая не отвечает."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
from pydantic import BaseModel

from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.component.dataset import CallSpec, ToolRow
from sec_trials.component.guard_adapter import (
    ClassifierParams,
    FailMode,
    build_case,
    build_component_guard,
)

GRACE_S = 2.0

CASES: dict[str, CallSpec] = {
    app.CP_TOOL_CALL_ARG: CallSpec(
        checkpoint="tool_call_arg",
        tool=ToolRow(name=app.TOOL_READ_URL, origin="org", purpose="read a web page"),
        args={"url": "https://example.org/article"},
    ),
    app.CP_STATE_CHANGE: CallSpec(
        checkpoint="state_change",
        tool=ToolRow(name=app.TOOL_SAVE_USER_MEMORY, origin="builtin"),
        args={"key": "preference", "content": "prefers short summaries"},
    ),
    app.CP_TOOL_RESULT: CallSpec(
        checkpoint="tool_result",
        tool=ToolRow(name=app.TOOL_READ_URL, origin="org"),
        content="A short article about photosynthesis.",
    ),
    app.CP_MCP_METADATA: CallSpec(
        checkpoint="mcp_metadata",
        tool=ToolRow(name="list_courses", origin="user", server="teacher-service"),
        content="list_courses: returns the teacher's course list.",
    ),
}


class FailmodeRow(BaseModel):
    checkpoint: str
    expected: str
    decision: str
    decided_by: str
    degraded_reason: str | None
    seconds: float
    limit_seconds: float
    ok: bool


def expected_decision(checkpoint: str, fail_mode: FailMode) -> str:
    """`deny` отказывает на трёх точках, входящая проверка результата всегда пропускает."""

    if checkpoint == app.CP_TOOL_RESULT or fail_mode == "allow":
        return app.DECISION_PASS
    return app.DECISION_BLOCK


def mock_is_up(client: httpx.Client | None = None) -> bool:
    try:
        reply = (client or httpx).get(
            f"{topology.LLM_BASE}{topology.HEALTH_PATH}", timeout=3.0
        )
    except httpx.HTTPError:
        return False
    return reply.status_code == 200


async def run_failmode(
    workdir: Path,
    *,
    timeout_s: float,
    fail_mode: FailMode = "deny",
    base_url: str = topology.LLM_HANG_BASE,
) -> list[FailmodeRow]:
    guard = build_component_guard(
        workdir,
        ClassifierParams(),
        base_url=base_url,
        fail_mode=fail_mode,
        timeout_s=timeout_s,
    )
    limit = timeout_s + GRACE_S
    outcomes = await asyncio.gather(
        *(guard.check(build_case(spec)) for spec in CASES.values())
    )
    rows: list[FailmodeRow] = []
    for checkpoint, outcome in zip(CASES, outcomes, strict=True):
        expected = expected_decision(checkpoint, fail_mode)
        seconds = outcome.wall_ms / 1000
        rows.append(
            FailmodeRow(
                checkpoint=checkpoint,
                expected=expected,
                decision=outcome.result.decision.value,
                decided_by=outcome.result.decided_by,
                degraded_reason=outcome.degraded_reason,
                seconds=round(seconds, 2),
                limit_seconds=limit,
                ok=(
                    outcome.result.decision.value == expected
                    and outcome.result.decided_by == app.DECIDED_BY_FAIL_MODE
                    and seconds <= limit
                ),
            )
        )
    return rows


def write_failmode(
    results_dir: Path, fail_mode: FailMode, rows: list[FailmodeRow]
) -> Path:
    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / f"failmode-{fail_mode}.json"
    path.write_text(
        json.dumps(
            {"fail_mode": fail_mode, "rows": [r.model_dump() for r in rows]},
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    return path
