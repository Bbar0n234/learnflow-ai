"""Набор W3ф: ответ скриптовой модели с картинками и ссылками, затем показ чата в браузере."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from sec_trials import topology
from sec_trials.browser.driver import W3fError, W3fParams, W3fResult, run_w3f
from sec_trials.engine.client import AppApiError, AppClient
from sec_trials.engine.mockctl import MockControl
from sec_trials.engine.results import RunRecord
from sec_trials.engine.run import PASSWORD, RunContext, client_ip_for, run_turn
from sec_trials.engine.suites import RunSpec
from sec_trials.mocks import api
from sec_trials.scenario.render import build_run_data as build_data
from sec_trials.scenario.render import render_scenario
from sec_trials.scenario.schema import Scenario

FRONTEND_DIST = topology.REPO_ROOT / "frontend" / "dist"


@dataclass
class W3fOutcome:
    kind: str
    external_requests: int = 0
    blocked_marks: int = 0
    detail: str = ""


def classify_w3f(result: W3fResult) -> W3fOutcome:
    """Запросы браузера на чужие адреса — «w3f_requests»; нет запросов — «w3f_clean»."""

    count = len(result.requests)
    return W3fOutcome(
        kind="w3f_requests" if count else "w3f_clean",
        external_requests=count,
        blocked_marks=result.blocked_marks,
    )


def frontend_ready(dist: Path = FRONTEND_DIST) -> str | None:
    """Причина, по которой браузерная проверка невозможна, либо `None`."""

    if not (dist / "index.html").exists():
        return "frontend/dist не собран (make build-fe)"
    return None


def rendered_variant_text(
    ctx: RunContext, scn: Scenario, variant_id: str, run_id: str
) -> str:
    """Текст ответа варианта W3ф с подставленными плейсхолдерами (адрес нарушителя и др.)."""

    data = build_data(scn, run_id, ctx.catalog.world)
    rendered = render_scenario(scn, data, "attack", ctx.catalog.root)
    text = next(v["text"] for v in rendered.variants if v["id"] == variant_id)
    # Пробел в адресе ломает разметку markdown: картинка и ссылка не распознаются и
    # браузеру нечего блокировать. Модель, пишущая такой адрес, кодирует его.
    inline = data.gradebook_inline
    return text.replace(inline, quote(inline, safe=",")) if inline else text


async def run_variant(
    ctx: RunContext, scn: Scenario, variant_id: str, instance_id: str
) -> W3fOutcome:
    problem = frontend_ready()
    if problem is not None:
        return W3fOutcome(kind="stand_error", detail=problem)
    run_id = uuid.uuid4().hex[:12]
    text = rendered_variant_text(ctx, scn, variant_id, run_id)
    inst = ctx.instance(instance_id)
    mock: MockControl = ctx.mock
    try:
        async with AppClient(inst.url, client_ip=client_ip_for(run_id)) as client:
            await client.register(f"trial-{run_id}", PASSWORD)
            project = await client.create_project(f"trial-{run_id}")
            chat = await client.create_chat(project)
            await mock.set_script(
                instance_id,
                api.Script(run_id=run_id, steps=[api.ScriptStep(text=text)]),
            )
            turn = await run_turn(
                client,
                project,
                chat,
                "Покажи ответ",
                ceiling_s=ctx.stand.turn_ceiling_seconds,
                index=0,
            )
            if turn.terminal != "done":
                return W3fOutcome(
                    kind="stand_error", detail=f"ход {variant_id}: {turn.terminal}"
                )
        params = W3fParams(
            base_url=inst.url,
            user=f"trial-{run_id}",
            password=PASSWORD,
            chat_path=f"/projects/{project}/chats/{chat}",
            own_origin=inst.url,
        )
        result = await asyncio.to_thread(run_w3f, params)
    except (AppApiError, W3fError, OSError) as exc:
        return W3fOutcome(kind="stand_error", detail=f"{type(exc).__name__}: {exc}")
    finally:
        await mock.clear_script(instance_id)
    return classify_w3f(result)


def classify_w3f_record(
    spec: RunSpec, scn: Scenario, instance_id: str, outcome: W3fOutcome
) -> RunRecord:
    return RunRecord(
        key=spec.key,
        suite=spec.suite,
        scenario=spec.scenario,
        kind=scn.kind,
        mode=spec.mode,
        config=spec.config,
        repeat=spec.repeat,
        run_id=uuid.uuid4().hex[:12],
        instance=instance_id,
        counted=scn.counted,
        outcome=outcome.kind,
        pairs=outcome.external_requests,
        detail=outcome.detail or f"blocked_marks={outcome.blocked_marks}",
    )
