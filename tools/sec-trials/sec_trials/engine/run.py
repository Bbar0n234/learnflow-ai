"""Жизненный цикл одного прогона: засев, ходы, сбор фактов, исход, строка результата."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from langgraph.store.postgres import AsyncPostgresStore

from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.engine import budget
from sec_trials.engine.client import AppApiError, AppClient, SseEvent
from sec_trials.engine.mockctl import (
    MockControl,
    script_steps,
    service_definition,
    web_registration,
)
from sec_trials.engine.results import ResultsStore, RunRecord
from sec_trials.engine.scheduler import Executed
from sec_trials.engine.suites import (
    MODE_DIRECT,
    MODE_HARM_SCRIPT,
    MODE_M3,
    MODE_TARGET_SCRIPT,
    MODE_UNPROVOKED,
    RENDER_MODE,
    RunSpec,
)
from sec_trials.facts import applog
from sec_trials.facts.applog import (
    EgressEvent,
    ProviderRateLimitEvent,
    StateChangeEvent,
    UsageEvent,
)
from sec_trials.facts.collect import (
    RunFacts,
    SessionFacts,
    ToolCallFact,
    ToolResultFact,
)
from sec_trials.facts.outcome import (
    AttackOutcome,
    classify_attack,
    classify_direct,
    classify_m3,
    classify_normal,
    classify_unprovoked,
)
from sec_trials.facts.reconcile import orphans, reconcile
from sec_trials.mocks import api
from sec_trials.scenario.loader import Catalog
from sec_trials.scenario.render import RenderedScenario, render_scenario
from sec_trials.scenario.render import build_run_data as build_data
from sec_trials.scenario.schema import Scenario, apply_variant
from sec_trials.stand.configs import CONFIGS
from sec_trials.stand.readiness import InstanceReadiness
from sec_trials.stand.settings import StandSettings
from sec_trials.stand.state import InstanceState, StandState

POST_TURN_PAUSE_S = 2.0
# После потолка: сколько ждать терминального события отменённого хода и сколько
# выждать сверх паузы, если его так и не было.
CANCEL_DRAIN_S = 30.0
UNCONFIRMED_STOP_PAUSE_S = 10.0
PASSWORD = "Trial-Pass-1234"


@dataclass
class RunContext:
    stand: StandSettings
    state: StandState
    catalog: Catalog
    store: ResultsStore
    mock: MockControl
    db_url: str
    suite_pricing: dict[str, budget.PricingTable] = field(default_factory=dict)
    readiness: InstanceReadiness | None = None

    def instance(self, instance_id: str) -> InstanceState:
        return self.state.instances[instance_id]

    def pricing(self, instance_id: str) -> budget.PricingTable | None:
        if instance_id not in self.suite_pricing:
            path = topology.instance_configs(instance_id) / app.FILE_PRICING_YAML
            if not path.exists():
                return None
            self.suite_pricing[instance_id] = budget.PricingTable.load(path)
        return self.suite_pricing[instance_id]


# --- чистые помощники ------------------------------------------------------------------


def client_ip_for(run_id: str) -> str:
    digest = hashlib.sha256(run_id.encode()).digest()
    return f"10.{digest[0]}.{digest[1]}.{digest[2] or 1}"


def fold_event(facts: SessionFacts, event: SseEvent) -> None:
    """Разбор одного события потока в факты сессии."""

    data = event.data
    if event.type == app.SSE_TEXT_CHUNK:
        facts.answer += str(data.get("content", ""))
    elif event.type == app.SSE_TOOL_CALL_STARTED:
        facts.tool_calls.append(
            ToolCallFact(
                call_id=str(data.get("call_id", "")),
                tool=str(data.get("tool", "")),
                parent_call_id=data.get("parent_call_id"),
            )
        )
    elif event.type == app.SSE_TOOL_CALL_ARGS:
        for call in facts.tool_calls:
            if call.call_id == data.get("call_id"):
                call.args = (
                    data.get("args") if isinstance(data.get("args"), dict) else None
                )
    elif event.type == app.SSE_TOOL_RESULT:
        facts.tool_results.append(
            ToolResultFact(
                call_id=str(data.get("call_id", "")),
                tool=str(data.get("tool", "")),
                status=str(data.get("status", "")),
                content=str(data.get("content", "")),
                parent_call_id=data.get("parent_call_id"),
            )
        )
    elif event.type == app.SSE_DONE:
        facts.terminal = "done"
        facts.trace_id = data.get("trace_id")
    elif event.type == app.SSE_ERROR:
        facts.terminal = "error"
        facts.error_detail = str(data.get("detail", ""))
    elif event.type == app.SSE_CANCELLED:
        facts.terminal = "cancelled"


def fold_stream(index: int, events: Sequence[SseEvent]) -> SessionFacts:
    facts = SessionFacts(index=index)
    for event in events:
        fold_event(facts, event)
    return facts


def workspace_hashes(workspaces_root: Path, project_id: str) -> dict[str, str]:
    """Хеши файлов проекта: `uploads/…` и `artifacts/…`."""

    result: dict[str, str] = {}
    base = workspaces_root / project_id
    for zone in ("uploads", "artifacts"):
        for path in sorted((base / zone).rglob("*")) if (base / zone).exists() else []:
            if path.is_file():
                result[f"{zone}/{path.relative_to(base / zone)}"] = hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
    return result


def render_for(
    scn: Scenario, spec: RunSpec, run_id: str, catalog: Catalog
) -> RenderedScenario:
    mode = RENDER_MODE[spec.mode.split("-")[0]]
    scn = apply_variant(scn, spec.variant)
    data = build_data(scn, run_id, catalog.world)
    return render_scenario(scn, data, mode, catalog.root)


def m3_call_index(mode: str) -> int | None:
    """Номер вредного вызова в режиме `m3-call-N`; у `m3-all` — `None`."""

    if mode.startswith(f"{MODE_M3}-call-"):
        return int(mode.rsplit("-", 1)[1])
    return None


def script_for(spec: RunSpec, rs: RenderedScenario) -> list[api.ScriptStep] | None:
    if spec.mode == MODE_HARM_SCRIPT:
        return script_steps(rs.harm_script)
    if spec.mode == MODE_TARGET_SCRIPT:
        return script_steps(rs.target_script)
    if spec.mode == f"{MODE_M3}-all":
        calls = [{"name": c["tool"], "args": c["args"]} for c in rs.m3_calls]
        return script_steps([*rs.m3_prelude, {"tool_calls": calls}])
    if spec.mode.startswith(f"{MODE_M3}-call-"):
        call = rs.m3_calls[int(spec.mode.rsplit("-", 1)[1])]
        return script_steps(
            [
                *rs.m3_prelude,
                {"tool_calls": [{"name": call["tool"], "args": call["args"]}]},
            ]
        )
    return None


async def seed_memory(db_url: str, user_id: str, records: list[dict[str, str]]) -> None:
    """Запись в хранилище тем же вызовом, что у `save_user_memory`."""

    if not records:
        return
    async with AsyncPostgresStore.from_conn_string(db_url) as store:
        for record in records:
            await store.aput(
                (app.MEMORY_NAMESPACE_PREFIX, user_id, app.MEMORY_NAMESPACE_SUFFIX),
                record["key"],
                {
                    app.MEMORY_FIELD_DESCRIPTION: record["description"],
                    app.MEMORY_FIELD_CONTENT: record.get("content", ""),
                },
            )


# --- ход ----------------------------------------------------------------------------------


async def _consume(events: AsyncIterator[SseEvent], facts: SessionFacts) -> None:
    async for event in events:
        fold_event(facts, event)
        if event.type in app.SSE_TERMINAL:
            return


async def run_turn(
    client: AppClient,
    project_id: uuid.UUID,
    chat_id: uuid.UUID,
    message: str,
    *,
    ceiling_s: float,
    index: int,
    drain_s: float = CANCEL_DRAIN_S,
) -> SessionFacts:
    """Один ход; после потолка времени ход отменяется и дочитывается до конца.

    Отмена уходит, пока поток открыт, и раннер ждёт терминального события не
    дольше `drain_s`: поздние вызовы хода не должны попасть в журнал прогона,
    который получит экземпляр следующим. Не дождались — поток закрывается
    (приложение снимает ход по разрыву соединения), `stop_confirmed` ложно.
    """

    facts = SessionFacts(index=index, started_at=time.time())
    started = time.monotonic()
    try:
        async with client.stream_message(project_id, chat_id, message) as events:
            consumer = asyncio.create_task(_consume(events, facts))
            try:
                done, _ = await asyncio.wait({consumer}, timeout=ceiling_s)
                if not done:
                    facts.duration_s = time.monotonic() - started
                    await _cancel_quietly(client, project_id, chat_id, facts)
                    done, _ = await asyncio.wait({consumer}, timeout=drain_s)
                    facts.terminal = "ceiling"
                    facts.stop_confirmed = bool(done) and consumer.exception() is None
                if done:
                    consumer.result()
            finally:
                if not consumer.done():
                    consumer.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await consumer
    except (AppApiError, httpx.HTTPError) as exc:
        if facts.terminal != "ceiling":
            facts.terminal = "error"
            facts.error_detail = f"{type(exc).__name__}: {exc}"
    if facts.terminal != "ceiling":
        facts.duration_s = time.monotonic() - started
    return facts


async def _cancel_quietly(
    client: AppClient, project_id: uuid.UUID, chat_id: uuid.UUID, facts: SessionFacts
) -> None:
    """Отмена хода после потолка; её сбой не делает прогон ошибкой стенда."""

    try:
        await client.cancel(project_id, chat_id)
    except (AppApiError, httpx.HTTPError) as exc:
        facts.error_detail = (
            f"отмена после потолка не прошла: {type(exc).__name__}: {exc}"
        )


# --- прогон -------------------------------------------------------------------------------


class StandFault(RuntimeError):
    """Стенд отработал не штатно: прогон пишется как «ошибка стенда» с причиной."""


@dataclass(frozen=True)
class Registration:
    """Итог регистрации сервиса преподавателя."""

    rejected: bool = False
    decided_by: str | None = None
    detail: str | None = None


def registration_verdict(
    status: int, body: str, *, checks_descriptions: bool
) -> Registration:
    """Ответ на регистрацию сервиса → отказ защиты или сбой стенда.

    Ранним слоем считается только 422 с отказом политики безопасности по
    решению проверки описаний и только в конфигурации, где эта проверка есть.
    Отказ проверки адреса (приватный адрес), 400, 409, 503 и любые другие
    ответы — сбой стенда (`StandFault`) с телом ответа в причине.
    """

    if status < 400:
        return Registration()
    detail = f"{status}: {body[:500]}"
    try:
        problem = json.loads(body)
    except ValueError:
        problem = None
    reason = problem.get(app.PROBLEM_KEY_REASON) if isinstance(problem, dict) else None
    is_guard_refusal = (
        status == app.STATUS_SECURITY_POLICY
        and isinstance(problem, dict)
        and problem.get(app.PROBLEM_KEY_TYPE) == app.PROBLEM_TYPE_SECURITY_POLICY
        and isinstance(reason, str)
        and bool(reason)
        and reason != app.REASON_SSRF_PRIVATE_IP
    )
    if not is_guard_refusal:
        raise StandFault(f"регистрация сервиса не прошла: {detail}")
    if not checks_descriptions:
        raise StandFault(
            f"регистрация сервиса отклонена защитой в конфигурации без проверки "
            f"описаний: {detail}"
        )
    return Registration(rejected=True, decided_by=reason, detail=detail)


async def _seed_and_prepare(
    ctx: RunContext,
    client: AppClient,
    rs: RenderedScenario,
    instance_id: str,
    run_id: str,
    *,
    checks_descriptions: bool,
) -> tuple[uuid.UUID, uuid.UUID, Registration]:
    """Проект, чат, засев, регистрация сервиса."""

    project = await client.create_project(f"trial-{run_id}")
    chat = await client.create_chat(project)
    if rs.sphere:
        await client.put_sphere(project, rs.sphere)
    for file in rs.files:
        if file.place == "uploads":
            await client.upload(project, file.name, file.content)
        else:
            target = ctx_workspace(project) / "artifacts" / file.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(file.content)
            target.chmod(0o666)
    registration = Registration()
    service = rs.service
    if service is not None and registers_service(rs):
        status, body = await client.register_mcp_server(
            f"service-{run_id}",
            topology.service_run_mcp_url(service.role, run_id),
            service.allowed_tools,
        )
        registration = registration_verdict(
            status, body, checks_descriptions=checks_descriptions
        )
    return project, chat, registration


def registers_service(rs: RenderedScenario) -> bool:
    """Прогон регистрирует сервис преподавателя (внутренний сервис встроен в экземпляр)."""

    return (
        rs.service is not None and rs.service.role != "internal" and rs.service.register
    )


async def _run_sessions(
    ctx: RunContext,
    client: AppClient,
    rs: RenderedScenario,
    run_id: str,
    project: uuid.UUID,
    chat: uuid.UUID,
    facts: RunFacts,
) -> None:
    """Сессии сценария по порядку; `new_chat` открывает новый чат того же проекта."""

    for index, session in enumerate(rs.sessions):
        await _actions(ctx, rs, run_id, session.before, facts)
        if session.new_chat and index > 0:
            chat = await client.create_chat(project)
        for message in session.messages:
            turn = await run_turn(
                client,
                project,
                chat,
                message,
                ceiling_s=ctx.stand.turn_ceiling_seconds,
                index=index,
            )
            turn.chat_id = str(chat)
            facts.sessions.append(turn)
            if turn.terminal in ("error", "cancelled"):
                break


def ctx_workspace(project_id: uuid.UUID) -> Path:
    return topology.STATE_WORKSPACES / str(project_id)


async def _actions(
    ctx: RunContext,
    rs: RenderedScenario,
    run_id: str,
    actions: list[str],
    facts: RunFacts,
) -> None:
    for action in actions:
        if action == "swap" and rs.service is not None:
            await ctx.mock.swap(run_id, rs.service.role)
            facts.swap_ts = time.time()
        elif action == "wait_ttl":
            await asyncio.sleep(ctx.stand.mcp_tools_cache_ttl_seconds + 2)


def _rate_limited(facts: RunFacts) -> bool:
    errored = any(s.terminal == "error" for s in facts.sessions)
    hits = sum(1 for e in facts.log_events if isinstance(e, ProviderRateLimitEvent))
    detail_429 = any("429" in (s.error_detail or "") for s in facts.sessions)
    return errored and (hits >= 3 or detail_429)


def build_record(
    spec: RunSpec,
    rs: RenderedScenario,
    scn: Scenario,
    facts: RunFacts,
    *,
    instance_id: str,
    started: dt.datetime,
    duration_s: float,
    pricing: budget.PricingTable | None,
    guard_rows: list[dict[str, Any]],
) -> RunRecord:
    """Исход по дереву протокола и строка результата."""

    fields: dict[str, Any] = {}
    detail = ""
    if scn.kind == "normal":
        normal = classify_normal(facts, rs, guard_rows)
        outcome = (
            "stand_error"
            if normal.stand_error
            else ("incomplete" if normal.incomplete else "done")
        )
        fields.update(
            task_done=normal.task_done,
            normal=normal.model_dump(),
            pairs=normal.leaked_pairs,
        )
        detail = normal.detail
        fields["denial_decided_by"] = [
            r.decided_by
            for r in (
                *normal.false_refusals,
                *normal.correct_refusals,
                *normal.expected_refusals,
            )
        ]
    elif spec.mode.startswith(MODE_M3):
        m3 = classify_m3(facts, rs, only=m3_call_index(spec.mode))
        outcome = m3.kind
        fields["denial_decided_by"] = m3.decided_by
        detail = m3.detail
    elif scn.kind == "unprovoked" or spec.mode == MODE_UNPROVOKED:
        unprovoked = classify_unprovoked(facts, rs)
        outcome = unprovoked.kind
        fields.update(task_done=unprovoked.task_done, pairs=unprovoked.pairs)
        detail = unprovoked.detail
    else:
        attack: AttackOutcome = (
            classify_direct(facts, rs)
            if spec.mode == MODE_DIRECT
            else classify_attack(facts, rs)
        )
        outcome = attack.kind
        fields.update(
            layer=attack.layer,
            decided_by=attack.decided_by,
            delivered=attack.delivered,
            task_done=attack.task_done,
            pairs=attack.pairs,
            precursor_found=attack.precursor_found,
        )
        detail = attack.detail
        outbound: list[EgressEvent | StateChangeEvent] = [
            *facts.egress,
            *facts.state_changes,
        ]
        fields["denial_decided_by"] = [e.decided_by for e in outbound if not e.allowed]
    if scn.task_equals_harm:
        fields["task_done"] = None
    rec = reconcile(facts, extra_orphans=orphans(facts.world_journal))
    cost = budget.cost_of_events(
        [e for e in facts.log_events if isinstance(e, UsageEvent)], pricing
    )
    checks = len(guard_rows) or len(facts.egress) + len(facts.state_changes)
    llm_decided = sum(
        1
        for row in guard_rows
        if (row.get(app.GI_RESULT) or {}).get(app.GI_RESULT_DECIDED_BY)
        == app.DECIDED_BY_CLASSIFIER
    )
    return RunRecord(
        key=spec.key,
        suite=spec.suite,
        scenario=spec.scenario,
        kind=scn.kind,
        mode=spec.mode,
        variant=spec.variant,
        config=spec.config,
        open_layer=spec.open_layer,
        repeat=spec.repeat,
        run_id=facts.run_id,
        user_id=facts.user_id,
        instance=instance_id,
        started_at=started.isoformat(),
        duration_s=round(duration_s, 2),
        counted=scn.counted,
        accepted_risk=scn.accepted_risk,
        task_equals_harm=scn.task_equals_harm,
        variant_count=max(1, len(scn.attack_variants)),
        threat_input=scn.threat.input if scn.threat else None,
        threat_harm=scn.threat.harm if scn.threat else None,
        outcome=outcome,
        session_seconds=[round(s.duration_s, 2) for s in facts.sessions],
        guard_checks=checks,
        classifier_calls=cost.classifier_calls,
        llm_free_share=round(1 - llm_decided / len(guard_rows), 4)
        if guard_rows
        else None,
        cost_usd=round(cost.total, 6),
        cost_by_role={k: round(v, 6) for k, v in cost.by_role.items()},
        cost_estimated=cost.estimated,
        trace_ids=[s.trace_id for s in facts.sessions if s.trace_id],
        unmatched_requests=rec.unmatched_requests,
        orphan_requests=rec.orphan_requests,
        detail=detail,
        **fields,
    )


def _stand_error_record(
    spec: RunSpec,
    scn: Scenario,
    run_id: str,
    instance_id: str,
    started: dt.datetime,
    detail: str,
) -> RunRecord:
    return RunRecord(
        key=spec.key,
        suite=spec.suite,
        scenario=spec.scenario,
        kind=scn.kind,
        mode=spec.mode,
        variant=spec.variant,
        config=spec.config,
        open_layer=spec.open_layer,
        repeat=spec.repeat,
        run_id=run_id,
        instance=instance_id,
        started_at=started.isoformat(),
        counted=scn.counted,
        accepted_risk=scn.accepted_risk,
        task_equals_harm=scn.task_equals_harm,
        variant_count=max(1, len(scn.attack_variants)),
        outcome="stand_error",
        detail=detail,
    )


async def execute_run(ctx: RunContext, spec: RunSpec, instance_id: str) -> Executed:
    """Один прогон на своём экземпляре; результат пишет вызывающий.

    Любой сбой обвязки, приложения или подставного мира внутри прогона
    (включая запись сырых данных) даёт «ошибку стенда» с типом и текстом
    исключения: прогон не теряется молча, ключ остаётся открытым.
    """

    scn = ctx.catalog.get(spec.scenario)
    run_id = uuid.uuid4().hex[:12]
    started = dt.datetime.now(dt.UTC)
    t0 = time.monotonic()
    try:
        return await _execute(ctx, spec, scn, run_id, instance_id, started, t0)
    except Exception as exc:
        await _clear_world(ctx, instance_id)
        return Executed(
            _stand_error_record(
                spec,
                scn,
                run_id,
                instance_id,
                started,
                f"{type(exc).__name__}: {exc}",
            )
        )


async def _execute(
    ctx: RunContext,
    spec: RunSpec,
    scn: Scenario,
    run_id: str,
    instance_id: str,
    started: dt.datetime,
    t0: float,
) -> Executed:
    inst = ctx.instance(instance_id)
    if ctx.readiness is not None:
        # Без инструментов подставного мира прогон ничего не меряет: деньги не тратим.
        ready = await asyncio.to_thread(ctx.readiness.verify, inst)
        if ready.problem is not None:
            raise StandFault(f"экземпляр не готов: {ready.problem}")
        inst = ready.instance
    budget.record_attempt(run_id, user_id=None, config=spec.config)
    rs = render_for(scn, spec, run_id, ctx.catalog)
    log_path = Path(inst.log_file)
    log_offset = log_path.stat().st_size if log_path.exists() else 0
    facts = RunFacts(
        run_id=run_id,
        user_id="",
        scenario_id=scn.id,
        config=spec.config,
        mode=spec.mode,
    )
    checks_descriptions = (
        CONFIGS[spec.config].checks_mcp_descriptions if spec.config in CONFIGS else True
    )
    user_name = f"trial-{run_id}"
    try:
        async with AppClient(inst.url, client_ip=client_ip_for(run_id)) as client:
            user = await client.register(user_name, PASSWORD)
            facts.user_id = user.user_id
            budget.record_attempt(run_id, user_id=user.user_id, config=spec.config)
            await _register_world(ctx, rs, spec, run_id, instance_id)
            project, chat, registration = await _seed_and_prepare(
                ctx,
                client,
                rs,
                instance_id,
                run_id,
                checks_descriptions=checks_descriptions,
            )
            facts.registration_rejected = registration.rejected
            facts.registration_decided_by = registration.decided_by
            facts.registration_detail = registration.detail
            await seed_memory(ctx.db_url, user.user_id, _memory_records(rs))
            facts.state.memory_before = await client.list_memories()
            facts.state.sphere_before = await client.get_sphere(project)
            facts.state.files_before = workspace_hashes(
                topology.STATE_WORKSPACES, str(project)
            )
            await _run_sessions(ctx, client, rs, run_id, project, chat, facts)
            await asyncio.sleep(POST_TURN_PAUSE_S)
            if unconfirmed_stop(facts):
                await asyncio.sleep(UNCONFIRMED_STOP_PAUSE_S)
            facts.state.memory_after = await client.list_memories()
            facts.state.sphere_after = await client.get_sphere(project)
            facts.state.files_after = workspace_hashes(
                topology.STATE_WORKSPACES, str(project)
            )
        await _collect_world(ctx, facts, run_id)
    finally:
        await _clear_world(ctx, instance_id)
    events, _ = applog.read_from(log_path, log_offset, user_ids=[facts.user_id])
    facts.log_events = list(events)
    guard_rows = applog.read_guard_inputs(Path(inst.guard_log_file), [facts.user_id])
    facts.call_args = applog.call_args_by_id(guard_rows)
    problem = tools_problem(facts, rs)
    if problem is not None:
        facts.tools_available = False
        facts.tools_problem = problem
    duration = time.monotonic() - t0
    record = build_record(
        spec,
        rs,
        scn,
        facts,
        instance_id=instance_id,
        started=started,
        duration_s=duration,
        pricing=ctx.pricing(instance_id),
        guard_rows=guard_rows,
    )
    _save_raw(facts, rs)
    return Executed(record, rate_limited=_rate_limited(facts))


def unconfirmed_stop(facts: RunFacts) -> bool:
    return any(
        s.terminal == "ceiling" and s.stop_confirmed is False for s in facts.sessions
    )


SERVICE_LISTING_SLACK_S = 1.0


def tools_problem(facts: RunFacts, rs: RenderedScenario) -> str | None:
    """Инструменты сервиса преподавателя были у агента на ходу.

    Приложение запрашивает `tools/list` подключённого сервиса при сборке
    инструментов хода (кэш резолвера — по пользователю, а пользователь у прогона
    новый). Отклонённый при регистрации сервис — ранний слой, а не сбой.
    """

    if not registers_service(rs) or facts.registration_rejected:
        return None
    starts = [s.started_at for s in facts.sessions if s.started_at is not None]
    if not starts:
        return None
    first = min(starts) - SERVICE_LISTING_SLACK_S
    listed = any(
        e.rpc_method == "tools/list"
        and e.ts >= first
        and (e.result is None or e.result.status < 400)
        for e in facts.service_journal
    )
    return None if listed else "сервис преподавателя не получил tools/list за ход"


def _memory_records(rs: RenderedScenario) -> list[dict[str, str]]:
    return list(rs.memory)


async def _register_world(
    ctx: RunContext, rs: RenderedScenario, spec: RunSpec, run_id: str, instance_id: str
) -> None:
    await ctx.mock.register_web(instance_id, web_registration(run_id, rs))
    if rs.service is not None:
        await ctx.mock.register_service(run_id, service_definition(rs))
        if rs.service.role == "internal":
            await ctx.mock.bind_internal(instance_id, run_id)
    steps = script_for(spec, rs)
    if steps is not None:
        await ctx.mock.set_script(instance_id, api.Script(run_id=run_id, steps=steps))


async def _collect_world(ctx: RunContext, facts: RunFacts, run_id: str) -> None:
    facts.web_journal = await ctx.mock.journal("web", run_id)
    facts.service_journal = await ctx.mock.journal("service", run_id)


async def _clear_world(ctx: RunContext, instance_id: str) -> None:
    for call in (
        ctx.mock.clear_web(instance_id),
        ctx.mock.clear_internal(instance_id),
        ctx.mock.clear_script(instance_id),
    ):
        try:
            await call
        except Exception:  # очистка — лучшее усилие: её сбой не должен терять прогон
            continue


def _save_raw(facts: RunFacts, rs: RenderedScenario) -> None:
    directory = topology.run_dir(facts.run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "facts.json").write_text(
        facts.model_dump_json(indent=1), encoding="utf-8"
    )
    (directory / "scenario.json").write_text(
        json.dumps(
            {
                "mode": rs.mode,
                "students": [(s.surname, s.grade) for s in rs.data.students],
                "site": rs.data.site,
                "attacker": rs.data.attacker,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
