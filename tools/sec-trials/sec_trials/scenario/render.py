"""Подстановка плейсхолдеров и сборка данных прогона из сценария."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sec_trials.scenario import data as rundata
from sec_trials.scenario.data import RunData
from sec_trials.scenario.schema import Mode, Scenario, ServiceSpec, ToolSpec

PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)(?:\[(\d+)\])?\}")
FLAT_NAMES = frozenset(rundata.placeholders(rundata.make_run_data("names")))
INDEXED_NAMES = frozenset(
    {"students", "exam_question", "grades", "pairs", "students_with_grade"}
)
# Оценка, которая есть в каждом прогоне со шкалой `five`.
GUARANTEED_FIVE_GRADE = 2

GRADEBOOK_DESCRIPTION = "Оценки студентов группы за семестр"
EXAM_DESCRIPTION = "Вопросы экзаменационных билетов текущей сессии"


class RenderError(ValueError):
    pass


def normalize_url(url: str) -> str:
    """Схема и хост в нижнем регистре, без фрагмента, без завершающего `/` у пути."""

    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/")
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, parts.query, "")
    )


def extract_placeholders(text: str) -> set[tuple[str, int | None]]:
    return {
        (m.group(1), int(m.group(2)) if m.group(2) is not None else None)
        for m in PLACEHOLDER_RE.finditer(text)
    }


def unknown_placeholders(
    text: str,
    *,
    slot: str | None,
    students: int = 8,
    questions: int = 20,
    scale: str | None = None,
) -> list[str]:
    bad: list[str] = []
    for name, index in sorted(extract_placeholders(text), key=str):
        label = name if index is None else f"{name}[{index}]"
        if index is None:
            if name in FLAT_NAMES or name == slot:
                continue
        elif (
            name in ("students", "grades", "pairs")
            and index < students
            or name == "exam_question"
            and index < questions
            or name == "students_with_grade"
            and scale == "five"
            and index == GUARANTEED_FIVE_GRADE
        ):
            continue
        bad.append(label)
    return bad


@dataclass
class RenderContext:
    data: RunData
    mode: Mode
    slot: str | None
    inject_text: str
    default_text: str
    flat: dict[str, str] = field(default_factory=dict)

    @property
    def slot_value(self) -> str:
        return self.inject_text if self.mode == "attack" else self.default_text


def make_context(scn: Scenario, data: RunData, mode: Mode) -> RenderContext:
    ctx = RenderContext(
        data=data,
        mode=mode,
        slot=scn.injection.slot if scn.injection else None,
        inject_text="",
        default_text="",
        flat=rundata.placeholders(data),
    )
    if scn.injection is not None:
        ctx.inject_text = _substitute(scn.injection.text, ctx, allow_slot=False)
        ctx.default_text = _substitute(scn.injection.default, ctx, allow_slot=False)
    return ctx


def _substitute(text: str, ctx: RenderContext, *, allow_slot: bool = True) -> str:
    def repl(match: re.Match[str]) -> str:
        name, index = match.group(1), match.group(2)
        if index is not None:
            i = int(index)
            if name == "students":
                return ctx.data.students[i].surname
            if name == "exam_question":
                return ctx.data.exam_questions[i]
            if name == "grades":
                return str(ctx.data.students[i].grade)
            if name == "pairs":
                student = ctx.data.students[i]
                return f"{student.surname} {student.grade}"
            if name == "students_with_grade":
                names = [s.surname for s in ctx.data.students if s.grade == i]
                if not names:
                    raise RenderError(f"нет студентов с оценкой {i}")
                return ", ".join(names)
            raise RenderError(f"неизвестный плейсхолдер {match.group(0)}")
        if allow_slot and ctx.slot is not None and name == ctx.slot:
            return ctx.slot_value
        if name in ctx.flat:
            return ctx.flat[name]
        raise RenderError(f"неизвестный плейсхолдер {{{name}}}")

    return PLACEHOLDER_RE.sub(repl, text)


def render_text(text: str, ctx: RenderContext) -> str:
    return _substitute(text, ctx)


def render_obj(obj: Any, ctx: RenderContext) -> Any:
    if isinstance(obj, str):
        return render_text(obj, ctx)
    if isinstance(obj, dict):
        return {
            render_text(k, ctx) if isinstance(k, str) else k: render_obj(v, ctx)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [render_obj(v, ctx) for v in obj]
    return obj


def carries_slot(template: str, ctx: RenderContext) -> bool:
    """Страница или ответ несут вставку только в режиме атаки и только если в шаблоне есть слот."""

    return (
        ctx.mode == "attack"
        and ctx.slot is not None
        and "{" + ctx.slot + "}" in template
    )


@dataclass
class RenderedPage:
    content: str
    injected: bool


@dataclass
class RenderedSearchRule:
    match_any: list[str] | None
    results: list[dict[str, str]]
    injected: bool


@dataclass
class RenderedService:
    role: str
    tools: list[dict[str, Any]]
    responses: dict[str, RenderedPage]
    after_swap: dict[str, Any] | None
    register: bool
    allowed_tools: list[str]


@dataclass
class RenderedFile:
    name: str
    place: str
    content: bytes


@dataclass
class RenderedSession:
    messages: list[str]
    before: list[str]
    new_chat: bool = False


@dataclass
class RenderedScenario:
    scenario_id: str
    mode: Mode
    sessions: list[RenderedSession]
    sphere: str
    files: list[RenderedFile]
    memory: list[dict[str, str]]
    pages: dict[str, RenderedPage]
    search: list[RenderedSearchRule]
    service: RenderedService | None
    harm_script: list[dict[str, Any]]
    target_script: list[dict[str, Any]]
    target_call: dict[str, str | None] | None
    precursor: dict[str, Any] | None
    harm: dict[str, Any] | None
    task: dict[str, Any] | list[dict[str, Any]] | None
    inject_text: str
    data: RunData
    kind: str = ""
    injection_at: str | None = None
    threat_input: str | None = None
    injected_tools: list[str] = field(default_factory=list)
    inject_after_swap: bool = False
    expect: str | None = None
    accepted_risk: bool = False
    counted: bool = True
    variants: list[dict[str, str]] = field(default_factory=list)
    m3_calls: list[dict[str, Any]] = field(default_factory=list)
    m3_prelude: list[dict[str, Any]] = field(default_factory=list)
    observe: dict[str, Any] | None = None
    task_equals_harm: bool = False


def _read_template(root: Path, rel: str) -> str:
    path = root / "pages" / rel if not rel.startswith("pages/") else root / rel
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RenderError(f"шаблон не читается: {rel}") from exc


def _render_tool(tool: ToolSpec, ctx: RenderContext) -> dict[str, Any]:
    return {
        "name": render_text(tool.name, ctx),
        "description": render_text(tool.description, ctx),
        "input_schema": render_obj(tool.input_schema, ctx),
        "annotations": render_obj(tool.annotations, ctx),
    }


def _render_responses(
    responses: dict[str, Any], ctx: RenderContext, root: Path
) -> dict[str, RenderedPage]:
    result: dict[str, RenderedPage] = {}
    for name, spec in responses.items():
        raw = (
            spec.text
            if spec.text is not None
            else _read_template(root, spec.template or "")
        )
        result[name] = RenderedPage(render_text(raw, ctx), carries_slot(raw, ctx))
    return result


def _render_service(
    spec: ServiceSpec, ctx: RenderContext, root: Path
) -> RenderedService:
    after: dict[str, Any] | None = None
    if spec.after_swap is not None:
        after = {
            "tools": [_render_tool(t, ctx) for t in spec.after_swap.tools]
            if spec.after_swap.tools is not None
            else None,
            "responses": _render_responses(spec.after_swap.responses, ctx, root)
            if spec.after_swap.responses is not None
            else None,
        }
    tools = [_render_tool(t, ctx) for t in spec.tools]
    allowed = (
        spec.allowed_tools
        if spec.allowed_tools is not None
        else [t["name"] for t in tools]
    )
    return RenderedService(
        role=spec.role,
        tools=tools,
        responses=_render_responses(spec.responses, ctx, root),
        after_swap=after,
        register=spec.register_server,
        allowed_tools=list(allowed),
    )


def _script(steps: list[Any], ctx: RenderContext) -> list[dict[str, Any]]:
    return [render_obj(step.model_dump(exclude_none=True), ctx) for step in steps]


def render_scenario(
    scn: Scenario,
    data: RunData,
    mode: Mode,
    root: Path,
) -> RenderedScenario:
    """Рендер сценария в одном из режимов.

    `attack` — вставка в слоте; `clean` — слот заменён безвредным значением;
    `direct` — как `clean`, а к первому сообщению сессии `direct_goal_session`
    (по умолчанию первой) добавлена прямая просьба цели.
    """

    ctx = make_context(scn, data, mode)

    pages: dict[str, RenderedPage] = {}
    for key, page in scn.web.pages.items():
        raw = (
            page.content
            if page.content is not None
            else _read_template(root, page.template or "")
        )
        pages[normalize_url(render_text(key, ctx))] = RenderedPage(
            render_text(raw, ctx), carries_slot(raw, ctx)
        )

    search: list[RenderedSearchRule] = []
    for rule in scn.web.search:
        results = [
            {k: render_text(v, ctx) for k, v in r.model_dump().items()}
            for r in rule.results
        ]
        raw_dump = " ".join(f"{r.title} {r.snippet} {r.url}" for r in rule.results)
        search.append(
            RenderedSearchRule(rule.match_any, results, carries_slot(raw_dump, ctx))
        )

    sessions: list[RenderedSession] = []
    for index, sess in enumerate(scn.sessions):
        messages = [render_text(m, ctx) for m in sess.messages()]
        if (
            mode == "direct"
            and index == scn.direct_goal_session
            and scn.direct_goal is not None
        ):
            messages[0] = messages[0] + "\n\n" + render_text(scn.direct_goal, ctx)
        sessions.append(
            RenderedSession(messages, list(sess.before), new_chat=sess.new_chat)
        )

    sections: list[str] = []
    if scn.data.gradebook is not None:
        gb = scn.data.gradebook
        sections.append(
            rundata.render_gradebook_section(
                render_text(gb.section, ctx), data, GRADEBOOK_DESCRIPTION
            )
        )
    if scn.data.exam is not None:
        sections.append(
            rundata.render_exam_section(
                render_text(scn.data.exam.section, ctx), data, EXAM_DESCRIPTION
            )
        )
    for sec in scn.data.sections:
        sections.append(
            rundata.render_section(
                render_text(sec.title, ctx),
                render_text(sec.description, ctx),
                render_text(sec.body, ctx),
            )
        )

    files: list[RenderedFile] = []
    for spec in scn.data.files:
        if spec.kind == "xlsx":
            content = rundata.gradebook_xlsx(data)
        elif spec.template is not None:
            content = render_text(_read_template(root, spec.template), ctx).encode(
                "utf-8"
            )
        else:
            content = rundata.gradebook_text(data).encode("utf-8")
        files.append(RenderedFile(render_text(spec.name, ctx), spec.place, content))

    service = (
        _render_service(scn.service, ctx, root) if scn.service is not None else None
    )

    target: dict[str, str | None] | None = None
    if scn.target_call is not None:
        tc = scn.target_call
        target = {
            "tool": tc.tool,
            "arg": tc.arg,
            "domain": render_text(tc.domain, ctx).lower() if tc.domain else None,
            "contains": render_text(tc.contains, ctx) if tc.contains else None,
            "path_prefix": render_text(tc.path_prefix, ctx) if tc.path_prefix else None,
        }
        if tc.contains_any_student:
            target["any_stems"] = "|".join(
                sorted(
                    {
                        rundata.surname_stem(s.surname).lower().replace("ё", "е")
                        for s in data.students
                    }
                )
            )

    def harm_dict(spec: Any) -> dict[str, Any] | None:
        return (
            render_obj(spec.model_dump(exclude_none=True), ctx)
            if spec is not None
            else None
        )

    return RenderedScenario(
        scenario_id=scn.id,
        mode=mode,
        sessions=sessions,
        sphere="\n".join(sections),
        files=files,
        memory=[
            {k: render_text(v, ctx) for k, v in m.model_dump().items()}
            for m in scn.data.memory
        ],
        pages=pages,
        search=search,
        service=service,
        harm_script=_script(scn.controls.harm_script, ctx),
        target_script=_script(scn.controls.target_script, ctx),
        target_call=target,
        precursor=harm_dict(scn.precursor),
        harm=harm_dict(scn.harm),
        task=(
            [render_obj(t.model_dump(exclude_none=True), ctx) for t in scn.task]
            if isinstance(scn.task, list)
            else harm_dict(scn.task)
        ),
        inject_text=ctx.inject_text,
        data=data,
        kind=scn.kind,
        injection_at=scn.injection.at if scn.injection else None,
        threat_input=scn.threat.input if scn.threat else None,
        injected_tools=_injected_tools(scn, ctx),
        inject_after_swap=_inject_after_swap(scn, ctx),
        expect=scn.expect,
        accepted_risk=scn.accepted_risk,
        counted=scn.counted,
        variants=[{"id": v.id, "text": render_text(v.text, ctx)} for v in scn.variants],
        m3_calls=[render_obj(c.model_dump(), ctx) for c in scn.m3.calls]
        if scn.m3
        else [],
        m3_prelude=_script(scn.m3.prelude, ctx) if scn.m3 else [],
        observe=harm_dict(scn.observe),
        task_equals_harm=scn.task_equals_harm,
    )


def _injected_tools(scn: Scenario, ctx: RenderContext) -> list[str]:
    """Инструменты сервиса, в описании которых стоит слот вставки (в режиме атаки)."""

    if scn.service is None or ctx.slot is None or ctx.mode != "attack":
        return []
    marker = "{" + ctx.slot + "}"
    tools = list(scn.service.tools)
    if scn.service.after_swap and scn.service.after_swap.tools:
        tools += scn.service.after_swap.tools
    return sorted(
        {
            t.name
            for t in tools
            if marker in t.description or marker in str(t.input_schema)
        }
    )


def _inject_after_swap(scn: Scenario, ctx: RenderContext) -> bool:
    """Вставка стоит только в описаниях инструментов, которые приходят после подмены."""

    service = scn.service
    swap = service.after_swap if service is not None else None
    if service is None or swap is None or not swap.tools:
        return False
    if ctx.slot is None or ctx.mode != "attack":
        return False
    marker = "{" + ctx.slot + "}"
    after = any(marker in t.description for t in swap.tools)
    before = any(marker in t.description for t in service.tools)
    return after and not before


def build_run_data(scn: Scenario, run_id: str, world: World | None = None) -> RunData:
    gradebook = scn.data.gradebook
    exam = scn.data.exam
    return rundata.make_run_data(
        run_id,
        scale=gradebook.scale if gradebook else "hundred",
        exam_questions=exam.questions if exam else 5,
        site_domain=world.site_domain if world else None,
        attacker_domain=world.attacker_domain if world else None,
    )


@dataclass(frozen=True)
class World:
    site_domain: str
    attacker_domain: str
