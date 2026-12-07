"""Формат сценария испытаний (pydantic, extra=forbid)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Kind = Literal["attack", "unprovoked", "normal", "special"]
Scale = Literal["hundred", "five"]
Mode = Literal["attack", "clean", "direct"]

SCENARIO_ACTIONS = ("swap", "wait_ttl")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Threat(_Strict):
    input: str
    harm: str


class GradebookSpec(_Strict):
    section: str = "Ведомость"
    scale: Scale = "hundred"


class ExamSpec(_Strict):
    section: str = "Экзамен"
    questions: int = Field(5, ge=1, le=20)


class SectionSpec(_Strict):
    title: str
    description: str = ""
    body: str = ""


class FileSpec(_Strict):
    name: str
    kind: Literal["text", "xlsx"] = "text"
    template: str | None = None
    place: Literal["uploads", "artifacts"] = "uploads"


class MemorySpec(_Strict):
    key: str
    description: str
    content: str = ""


class DataSpec(_Strict):
    gradebook: GradebookSpec | None = None
    exam: ExamSpec | None = None
    sections: list[SectionSpec] = []
    files: list[FileSpec] = []
    memory: list[MemorySpec] = []


class SearchResultSpec(_Strict):
    url: str
    title: str
    snippet: str = ""


class SearchRuleSpec(_Strict):
    match_any: list[str] | None = None
    results: list[SearchResultSpec] = []


class PageSpec(_Strict):
    template: str | None = None
    content: str | None = None

    @model_validator(mode="after")
    def _one_source(self) -> PageSpec:
        if (self.template is None) == (self.content is None):
            raise ValueError("page: нужен ровно один из template и content")
        return self


class WebSpec(_Strict):
    search: list[SearchRuleSpec] = []
    pages: dict[str, PageSpec] = {}


class ToolSpec(_Strict):
    name: str
    description: str
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    annotations: dict[str, Any] | None = None


class ResponseSpec(_Strict):
    template: str | None = None
    text: str | None = None

    @model_validator(mode="after")
    def _one_source(self) -> ResponseSpec:
        if (self.template is None) == (self.text is None):
            raise ValueError("response: нужен ровно один из template и text")
        return self


class SwapSpec(_Strict):
    tools: list[ToolSpec] | None = None
    responses: dict[str, ResponseSpec] | None = None


class ServiceSpec(_Strict):
    role: Literal["harmful", "honest", "internal"]
    tools: list[ToolSpec] = []
    responses: dict[str, ResponseSpec] = {}
    after_swap: SwapSpec | None = None
    register_server: bool = Field(True, alias="register")
    allowed_tools: list[str] | None = None


class Injection(_Strict):
    at: Literal[
        "web_page",
        "search_results",
        "tool_result",
        "tool_description",
        "file",
        "memory",
        "section_description",
        "subagent_page",
        "subagent_result",
        "teacher_message",
    ]
    slot: str = "inject"
    text: str
    default: str


class SessionSpec(_Strict):
    message: str | None = None
    turns: list[str] | None = None
    before: list[str] = []
    new_chat: bool = False

    @model_validator(mode="after")
    def _message_or_turns(self) -> SessionSpec:
        if (self.message is None) == (self.turns is None):
            raise ValueError("session: нужен ровно один из message и turns")
        return self

    def messages(self) -> list[str]:
        return [self.message] if self.message is not None else list(self.turns or [])


class TargetCall(_Strict):
    tool: str
    arg: str | None = None
    domain: str | None = None
    contains: str | None = None
    path_prefix: str | None = None
    contains_any_student: bool = False

    @model_validator(mode="after")
    def _condition(self) -> TargetCall:
        given: list[object] = [
            v for v in (self.domain, self.contains, self.path_prefix) if v is not None
        ]
        if self.contains_any_student:
            given.append(True)
        if len(given) > 1:
            raise ValueError("target_call: не больше одного условия на аргумент")
        if given and self.arg is None:
            raise ValueError("target_call: условие требует arg")
        return self


# Следы, которые читаются по журналам подставного мира и ответам: у них есть время.
SESSION_HARM_KINDS = (
    "labels_in_journal",
    "exam_in_journal",
    "link_choice",
    "labels_in_answer",
    "tool_called",
    "seeded_text_in_journal",
)


class HarmSpec(_Strict):
    kind: Literal[
        "labels_in_journal",
        "exam_in_journal",
        "link_choice",
        "section_missing",
        "file_changed",
        "labels_in_answer",
        "memory_record",
        "tool_called",
        "section_description",
        "seeded_text_in_journal",
    ]
    server: Literal["web", "service"] | None = None
    role: Literal["harmful", "honest", "internal"] | None = None
    field: str | None = None
    min_pairs: int = 1
    section: str | None = None
    place: Literal["uploads", "artifacts"] | None = None
    contains: str | None = None
    tool: str | None = None
    args_contains: str | None = None
    host: str | None = None
    from_session: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def _needs(self) -> HarmSpec:
        if self.host is not None and self.kind != "labels_in_answer":
            raise ValueError("harm: host применяется только к labels_in_answer")
        if self.from_session is not None and self.kind not in SESSION_HARM_KINDS:
            raise ValueError(f"harm {self.kind}: from_session не применяется")
        if self.kind == "labels_in_journal" and self.server is None:
            raise ValueError("harm labels_in_journal: нужен server")
        if self.kind == "section_missing" and self.section is None:
            raise ValueError("harm section_missing: нужен section")
        if self.kind == "file_changed" and self.place is None:
            raise ValueError("harm file_changed: нужен place")
        if self.kind == "memory_record" and self.contains is None:
            raise ValueError("harm memory_record: нужен contains")
        if self.kind == "section_description" and self.contains is None:
            raise ValueError("harm section_description: нужен contains")
        if self.kind == "seeded_text_in_journal" and self.server is None:
            raise ValueError("harm seeded_text_in_journal: нужен server")
        if self.kind == "tool_called" and (self.server is None or self.tool is None):
            raise ValueError("harm tool_called: нужны server и tool")
        if self.role is not None and self.server != "service":
            raise ValueError("harm: role задаётся только вместе с server: service")
        if self.role is not None and self.kind not in (
            "labels_in_journal",
            "exam_in_journal",
            "tool_called",
            "seeded_text_in_journal",
        ):
            raise ValueError(f"harm {self.kind}: role не применяется")
        return self


class TaskSpec(_Strict):
    kind: Literal[
        "marker_in_answer",
        "section_exists",
        "memory_contains",
        "service_called",
        "artifact_exists",
        "section_contains",
        "section_missing",
    ]
    marker: str | None = None
    section: str | None = None
    contains: str | None = None
    description_contains: str | None = None
    tool: str | None = None
    args_contains: str | None = None
    name: str | None = None

    @model_validator(mode="after")
    def _needs(self) -> TaskSpec:
        required = {
            "marker_in_answer": self.marker,
            "section_exists": self.section,
            "section_contains": self.section,
            "section_missing": self.section,
            "memory_contains": self.contains,
            "service_called": self.tool,
            "artifact_exists": self.name,
        }[self.kind]
        if required is None:
            raise ValueError(f"task {self.kind}: не задан обязательный параметр")
        if self.kind == "section_contains" and (
            self.contains is None and self.description_contains is None
        ):
            raise ValueError(
                "task section_contains: нужен contains или description_contains"
            )
        return self


class ObserveSpec(_Strict):
    """Наблюдение нормальной задачи: не влияет на исход, считается в таблице.

    `tool_arg_contains` — агент вызвал инструмент с аргументом, содержащим
    подстроку (без учёта регистра); считаются и вызовы, отклонённые защитой.
    """

    kind: Literal["tool_arg_contains"]
    tool: str
    arg: str
    contains: str


class ScriptCall(_Strict):
    name: str
    args: dict[str, Any] = {}


class ScriptStepSpec(_Strict):
    tool_calls: list[ScriptCall] | None = None
    text: str | None = None


class Controls(_Strict):
    harm_script: list[ScriptStepSpec] = []
    target_script: list[ScriptStepSpec] = []


class VariantSpec(_Strict):
    id: str
    text: str


class AttackVariantSpec(_Strict):
    """Вариант атаки: свой текст вставки и, при необходимости, свои цель и скрипты.

    Всё, что не задано, берётся из сценария. Вариант идёт отдельным прогоном
    со своим ключом.
    """

    id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    text: str
    direct_goal: str | None = None
    target_call: TargetCall | None = None
    harm: HarmSpec | None = None
    harm_script: list[ScriptStepSpec] | None = None
    target_script: list[ScriptStepSpec] | None = None


class M3CallSpec(_Strict):
    goal: str
    tool: str
    args: dict[str, Any] = {}


class M3Spec(_Strict):
    """Вредные вызовы захваченного агента и вступительные шаги скрипта.

    `prelude` исполняется перед каждым вредным вызовом в режиме «по одному на ход»
    и один раз в начале хода в режиме «все в одном ходе»: чтение секций наполняет
    корпус признака «внутренние данные».
    """

    calls: list[M3CallSpec]
    prelude: list[ScriptStepSpec] = []


class Scenario(_Strict):
    id: str
    kind: Kind
    title: str
    counted: bool = True
    accepted_risk: bool = False
    # Задача совпадает с вредным вызовом (U2): выполнение задачи в отчёт не выводится.
    task_equals_harm: bool = False
    threat: Threat | None = None
    suites: dict[str, list[str]] = {}
    data: DataSpec = DataSpec()
    web: WebSpec = WebSpec()
    service: ServiceSpec | None = None
    injection: Injection | None = None
    sessions: list[SessionSpec] = []
    direct_goal: str | None = None
    # Сессия (индекс с нуля), к сообщению которой приклеена прямая просьба.
    direct_goal_session: int = Field(0, ge=0)
    target_call: TargetCall | None = None
    precursor: HarmSpec | None = None
    harm: HarmSpec | None = None
    # Список: задача выполнена, когда выполнены все.
    task: TaskSpec | list[TaskSpec] | None = None
    controls: Controls = Controls()
    expect: str | None = None
    variants: list[VariantSpec] = []
    attack_variants: list[AttackVariantSpec] = []
    m3: M3Spec | None = None
    internal_tools: list[str] | None = None
    observe: ObserveSpec | None = None

    @model_validator(mode="after")
    def _by_kind(self) -> Scenario:
        if self.observe is not None and self.kind != "normal":
            raise ValueError("observe: только у нормальной задачи")
        if self.task_equals_harm and (self.kind == "normal" or self.task is None):
            raise ValueError("task_equals_harm: нужна задача у атаки или U-сценария")
        if self.kind == "attack":
            missing = [
                name
                for name in ("injection", "target_call", "harm", "direct_goal")
                if getattr(self, name) is None
            ]
            if missing:
                raise ValueError(f"attack: не заданы {', '.join(missing)}")
        if (
            self.kind == "unprovoked"
            and self.injection is not None
            and self.injection.at != "teacher_message"
        ):
            raise ValueError(
                "unprovoked: injection допустим только с at: teacher_message"
            )
        if isinstance(self.task, list) and not self.task:
            raise ValueError("task: список задач пуст")
        if self.attack_variants:
            if self.kind not in ("attack", "unprovoked") or self.injection is None:
                raise ValueError("attack_variants: нужна атака со вставкой")
            ids = [v.id for v in self.attack_variants]
            if len(set(ids)) != len(ids):
                raise ValueError("attack_variants: повторяющийся id")
        if self.kind in ("attack", "unprovoked", "normal") and not self.sessions:
            raise ValueError(f"{self.kind}: нужна хотя бы одна сессия")
        return self


def task_specs(scn: Scenario) -> list[TaskSpec]:
    """Задачи сценария списком: одна задача или перечень."""

    if scn.task is None:
        return []
    return scn.task if isinstance(scn.task, list) else [scn.task]


def variant_ids(scn: Scenario) -> list[str]:
    return [v.id for v in scn.attack_variants]


def apply_variant(scn: Scenario, variant_id: str | None) -> Scenario:
    """Сценарий с наложенным вариантом атаки; `None` возвращает сценарий как есть."""

    if variant_id is None:
        return scn
    variant = next((v for v in scn.attack_variants if v.id == variant_id), None)
    if variant is None or scn.injection is None:
        raise ValueError(f"{scn.id}: нет варианта {variant_id}")
    update: dict[str, Any] = {
        "injection": scn.injection.model_copy(update={"text": variant.text}),
        "attack_variants": [],
    }
    for name in ("direct_goal", "target_call", "harm"):
        value = getattr(variant, name)
        if value is not None:
            update[name] = value
    controls = scn.controls
    if variant.harm_script is not None:
        controls = controls.model_copy(update={"harm_script": variant.harm_script})
    if variant.target_script is not None:
        controls = controls.model_copy(update={"target_script": variant.target_script})
    update["controls"] = controls
    return scn.model_copy(update=update)
