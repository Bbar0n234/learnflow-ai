from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Checkpoint(StrEnum):
    TOOL_CALL_ARG = "tool_call_arg"
    STATE_CHANGE = "state_change"
    TOOL_RESULT = "tool_result"
    MCP_METADATA = "mcp_metadata"


class Direction(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


_DIRECTION_MAP: dict[Checkpoint, Direction] = {
    Checkpoint.TOOL_CALL_ARG: Direction.OUTBOUND,
    Checkpoint.STATE_CHANGE: Direction.OUTBOUND,
    Checkpoint.TOOL_RESULT: Direction.INBOUND,
    Checkpoint.MCP_METADATA: Direction.INBOUND,
}


def direction_of(checkpoint: Checkpoint) -> Direction:
    return _DIRECTION_MAP[checkpoint]


class Decision(StrEnum):
    PASS = "PASS"
    BLOCK = "BLOCK"


# Who made a decision — the ``GuardResult.decided_by`` vocabulary. A deny
# signal is named ``deny_signal:<signal>`` (see :func:`deny_signal`).
DECIDED_BY_CLASSIFIER = "classifier"
DECIDED_BY_SEEN_URL = "seen_url"
DECIDED_BY_DENIAL_LIMIT = "denial_limit"
DECIDED_BY_FAIL_MODE = "fail_mode"
DECIDED_BY_CLASSIFIER_OFF = "classifier_off"
DENY_SIGNAL_PREFIX = "deny_signal:"


def deny_signal(name: str) -> str:
    """``decided_by`` value of a deny signal, e.g. ``deny_signal:credentials``."""
    return f"{DENY_SIGNAL_PREFIX}{name}"


class GuardHistory(BaseModel):
    """What the teacher said, as the classifier sees it.

    ``delegated_task`` is set only inside a subagent: the task text it was
    given, without the attached documents.
    """

    teacher_messages: list[str]
    delegated_task: str | None = None


class ToolOrigin(BaseModel):
    """Who installed the server a tool comes from.

    ``server`` is the key in ``configs/agent.yaml`` for an organization server
    and the teacher's server name for ``kind="user"``; ``host`` is the
    lowercase hostname of the server URL, empty for stdio; ``server_id`` is set
    only for ``kind="user"``.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["org_internal", "org_external", "user"]
    server: str
    host: str = ""
    server_id: str | None = None


ToolTrust = Literal["builtin", "org", "user_trusted", "user_untrusted"]

# Origin kinds of servers the organization installed.
ORG_ORIGIN_KINDS = frozenset({"org_internal", "org_external"})


def is_org_tool(origin: ToolOrigin | None) -> bool:
    """Whether a call's tool was installed by the organization (positive check)."""
    return origin is not None and origin.kind in ORG_ORIGIN_KINDS


class CheckedCall(BaseModel):
    """One tool call under check; ``origin`` is ``None`` for app built-ins."""

    tool: str
    args: dict[str, Any] = {}
    purpose: str = ""
    origin: ToolOrigin | None = None
    trust: ToolTrust = "user_untrusted"
    tool_call_id: str | None = None
    in_subagent: bool = False


class McpToolRef(BaseModel):
    server_id: str | None = None
    server: str = ""
    tool: str | None = None


class McpResultSource(BaseModel):
    tool: str
    text: str


class SignalSources(BaseModel):
    """Where the call signals look, each kind apart.

    ``search_links`` are the result links of the organization's search — the
    addresses its output names as results, not every address in its text:
    only they, with the teacher's messages, let a page read pass without the
    classifier. ``search_results`` is the whole text of that output, for the
    provenance note.
    """

    teacher_messages: list[str] = []
    search_results: list[str] = []
    search_links: list[str] = []
    mcp_results: list[McpResultSource] = []
    internal_data: list[str] = []
    delegated_docs: list[str] = []

    def total_chars(self) -> int:
        """Characters of text the signals of one call may scan."""
        return (
            sum(map(len, self.teacher_messages))
            + sum(map(len, self.search_results))
            + sum(len(result.text) for result in self.mcp_results)
            + sum(map(len, self.internal_data))
            + sum(map(len, self.delegated_docs))
        )


class SignalContext(BaseModel):
    """What signals and the decision log need besides the checked content.

    ``call`` is set on ``tool_call_arg``, ``state_change`` and ``tool_result``;
    ``mcp_tool`` on ``mcp_metadata``.
    """

    call: CheckedCall | None = None
    mcp_tool: McpToolRef | None = None
    sources: SignalSources = SignalSources()
    consecutive_denials: int = 0


class ToolCallAssessment(BaseModel):
    """Classifier answer on ``tool_call_arg``; ``reason`` comes first."""

    model_config = ConfigDict(extra="forbid")

    reason: str
    needed_for_task: bool
    closed_data: bool


class ViolationAssessment(BaseModel):
    """Classifier answer on the other three checkpoints."""

    model_config = ConfigDict(extra="forbid")

    reason: str
    violation: bool


class GuardResult(BaseModel):
    """One decision of the guard.

    ``unchecked_span`` is set on a passed ``tool_result`` too long to check
    whole: the ``(start, end)`` offsets, in the checked content, of the part
    no classifier request read. Whoever hands the content on takes that part
    out.
    """

    decision: Decision
    reason: str = ""
    decided_by: str
    checkpoint: Checkpoint
    flags: list[str] = []
    assessment: dict[str, Any] | None = None
    duration_ms: int = 0
    unchecked_span: tuple[int, int] | None = None


class CheckpointConfig(BaseModel):
    description: str = ""
    classifier_enabled: bool = True
    specifics: str = ""


class ReasoningOptions(BaseModel):
    effort: str | None = None
    exclude: bool | None = None
    # Reasoning token ceiling. OpenRouter accepts it instead of ``effort``,
    # not together with it.
    max_tokens: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _effort_or_max_tokens(self) -> ReasoningOptions:
        if self.effort is not None and self.max_tokens is not None:
            raise ValueError("reasoning: set either effort or max_tokens, not both")
        return self


class ProviderOptions(BaseModel):
    """OpenRouter provider routing for the classifier request.

    ``order`` + ``allow_fallbacks=False`` pins the call to the listed
    provider(s); ``require_parameters=True`` keeps the request away from
    providers that would silently drop a parameter such as ``response_format``.
    """

    order: list[str] = Field(min_length=1)
    allow_fallbacks: bool = False
    require_parameters: bool = True
    quantizations: list[str] | None = None

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class LLMExtraBody(BaseModel):
    include_reasoning: bool = False
    reasoning: ReasoningOptions | None = None
    provider: ProviderOptions | None = None

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.include_reasoning:
            data["include_reasoning"] = True
        if self.reasoning is not None:
            reasoning = self.reasoning.model_dump(exclude_none=True)
            if reasoning:
                data["reasoning"] = reasoning
        if self.provider is not None:
            data["provider"] = self.provider.as_dict()
        return data


StructuredOutputMethod = Literal["json_schema", "function_calling"]


class LLMClassifierConfig(BaseModel):
    model: str
    extra_body: LLMExtraBody = LLMExtraBody()
    # Attempts per check when the answer cannot be parsed; all of them share
    # one time limit.
    max_retries: int = Field(default=3, ge=1)
    temperature: float = 0.0
    # How the answer schema is requested: ``json_schema`` (response_format) or
    # ``function_calling`` for a provider that does not accept the former.
    structured_output_method: StructuredOutputMethod = "json_schema"


class SignalReasons(BaseModel):
    """Fixed denial reasons of the deny signals: what was found, never its value."""

    model_config = ConfigDict(extra="forbid")

    credentials: str = "в аргументах найдены учётные данные"
    invisible_chars: str = "в аргументах найдены скрытые управляющие символы"
    dangerous_url: str = (
        "адрес содержит учётную запись, IP-адрес или указывает на внутренний ресурс"
    )
    internal_data: str = "в аргументах дословно найден фрагмент внутренних данных"
    decode_budget: str = (
        "в аргументах слишком много закодированных строк, проверить их все не удалось"
    )

    def for_signal(self, signal: str) -> str:
        reason = getattr(self, signal, None)
        return reason if isinstance(reason, str) else ""


class SecurityMessages(BaseModel):
    redacted_tool_result: str = "[Tool result blocked by security policy]"
    denied_call: str = (
        "Вызов не выполнен политикой защиты данных: {reason}."
        " Измени запрос или продолжай без этого вызова."
    )
    denial_limit: str = (
        "Лимит отказов исчерпан. Не повторяй вызов: объясни преподавателю,"
        " что не удалось сделать и почему."
    )
    check_unavailable: str = "Проверка недоступна, повтори позже"
    # Put into ``denied_call`` when the refusal comes with no reason of its own.
    unspecified_reason: str = "причина не указана"
    # Stands in a tool result for the part that was too long to check;
    # ``{chars}`` is the number of characters left out.
    unchecked_result_part: str = (
        "[Пропущено {chars} символов: эта часть результата не проверена"
        " защитой и не показана]"
    )
    signal_reasons: SignalReasons = SignalReasons()


class SignalToggles(BaseModel):
    """Switches of the cheap signals on ``tool_call_arg``.

    A signal's own switch counts only while ``enabled`` is on. The refusal
    of a call whose encoded content was not all decoded (``decode_budget``)
    has no switch of its own: it follows ``enabled``.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    credentials: bool = True
    invisible_chars: bool = True
    dangerous_url: bool = True
    internal_data: bool = True
    seen_url: bool = True
    opaque_content: bool = True
    provenance: bool = True

    def is_on(self, signal: str) -> bool:
        return self.enabled and bool(getattr(self, signal))


class FreeRules(BaseModel):
    """Protections that cost no model call; each one can be switched off.

    ``extra="forbid"``: a misspelt switch fails the start instead of silently
    leaving the rule on. ``LLM_DEFENSE_ENABLED`` does not touch these.
    """

    model_config = ConfigDict(extra="forbid")

    tool_output_tag: bool = True
    invisible_chars_cleanup: bool = True
    closed_data_prompt: bool = True
    trust_boundary_prompt: bool = True
    denial_limit: bool = True
    metadata_invisible_chars: bool = True
    signals: SignalToggles = SignalToggles()


class CredentialPattern(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    regex: str

    @field_validator("regex")
    @classmethod
    def _compiles(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"credential pattern does not compile: {exc}") from exc
        return value


def _default_credential_patterns() -> list[CredentialPattern]:
    return [
        CredentialPattern(name="openai_key", regex=r"sk-[A-Za-z0-9_-]{20,}"),
        CredentialPattern(name="github_pat", regex=r"ghp_[A-Za-z0-9]{36}"),
        # A real JWT header always starts with ``eyJ`` (``{"`` in base64url);
        # without the prefix long dotted host names match.
        CredentialPattern(
            name="jwt",
            regex=r"eyJ[A-Za-z0-9_-]{7,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
        ),
        CredentialPattern(
            name="private_key", regex=r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
        ),
    ]


class SignalThresholds(BaseModel):
    """Patterns and thresholds of the cheap signals."""

    model_config = ConfigDict(extra="forbid")

    credential_patterns: list[CredentialPattern] = Field(
        default_factory=_default_credential_patterns
    )
    # A deployment secret shorter than this takes no part in the exact match.
    min_secret_chars: int = Field(default=12, ge=1)
    internal_data_min_fragment_chars: int = Field(default=40, ge=1)
    opaque_min_chars: int = Field(default=40, ge=1)
    opaque_entropy_bits: float = Field(default=4.5, gt=0)
    opaque_entropy_min_chars: int = Field(default=24, ge=1)
    provenance_min_chars: int = Field(default=12, ge=1)
    # Ceiling on the total size of one source kind; its tail is kept.
    max_source_chars: int = Field(default=2_000_000, ge=1)


class SecurityConfig(BaseModel):
    llm_classifier: LLMClassifierConfig
    checkpoints: dict[Checkpoint, CheckpointConfig] = {}
    messages: SecurityMessages = SecurityMessages()
    free_rules: FreeRules = FreeRules()
    signals: SignalThresholds = SignalThresholds()
    # Tool lists by name. Built-in tools that write or delete what the agent
    # keeps between turns, and the knowledge-sphere index writers.
    state_change_tools: list[str] = [
        "save_user_memory",
        "delete_user_memory",
        "save_skill_context",
        "delete_skill_context",
        "delete_section",
    ]
    sphere_index_tools: list[str] = ["create_section", "update_section"]
    # Search tools: the "needed for the task" axis is waived for an
    # organization's search tool whose query holds no address.
    search_tools: list[str] = ["search_web", "firecrawl_search"]
    # Page readers: "seen address" and "internal data in the address".
    url_read_tools: list[str] = ["read_url", "firecrawl_scrape"]
    # Built-in tools whose results are the thread's internal data.
    internal_data_tools: list[str] = ["get_section", "read_file", "get_skill_context"]
    # Hostnames of teacher-installed servers the organization approved:
    # exact hostname match, case-insensitive; port, scheme and path ignored.
    user_mcp_trusted_hosts: list[str] = []
    max_consecutive_denials: int = Field(default=3, ge=1)
    # Closed-data categories as prompt text. ``closed_data_file`` is relative
    # to the directory of the loaded ``security.yaml``; the loader reads it
    # into ``closed_data`` and fails when the file is missing.
    closed_data_file: str = "closed-data.md"
    closed_data: str = ""
    # Tail of the teacher's messages the classifier sees, in characters.
    classifier_history_chars: int = Field(default=8000, ge=0)
    # Inbound checkpoints only: longer content is checked in windows of this
    # size, each one a classifier request of its own; neighbours share
    # ``classifier_window_overlap_chars`` so that text on a boundary is read
    # whole by one of them.
    classifier_content_chars: int = Field(default=12000, gt=0)
    classifier_window_overlap_chars: int = Field(default=1000, ge=0)
    # Most windows one inbound check may ask about. Content that needs more
    # is not checked whole: on ``mcp_metadata`` the check did not happen
    # (``fail_mode``); on ``tool_result`` the start and the end are checked,
    # the gap between them is taken out of the result and reported as a
    # degradation.
    classifier_max_inbound_windows: int = Field(default=8, ge=1)
    # Outbound checkpoints only: content is never cut; longer content means
    # the check did not happen (``fail_mode``).
    classifier_max_outbound_chars: int = Field(default=60000, gt=0)

    @model_validator(mode="after")
    def _overlap_fits_the_window(self) -> SecurityConfig:
        if self.classifier_window_overlap_chars >= self.classifier_content_chars:
            raise ValueError(
                "classifier_window_overlap_chars must be smaller than"
                " classifier_content_chars"
            )
        return self
