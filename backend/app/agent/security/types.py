from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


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
    teacher_messages: list[str] = []
    search_results: list[str] = []
    mcp_results: list[McpResultSource] = []
    internal_data: list[str] = []
    delegated_docs: list[str] = []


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
    decision: Decision
    reason: str = ""
    decided_by: str
    checkpoint: Checkpoint
    flags: list[str] = []
    assessment: dict[str, Any] | None = None
    duration_ms: int = 0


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


class SecurityMessages(BaseModel):
    redacted_tool_result: str = "[Tool result blocked by security policy]"
    check_unavailable: str = "Проверка недоступна, повтори позже"


class SecurityConfig(BaseModel):
    llm_classifier: LLMClassifierConfig
    checkpoints: dict[Checkpoint, CheckpointConfig] = {}
    messages: SecurityMessages = SecurityMessages()
    # Closed-data categories as prompt text. ``closed_data_file`` is relative
    # to the directory of the loaded ``security.yaml``; the loader reads it
    # into ``closed_data`` and fails when the file is missing.
    closed_data_file: str = "closed-data.md"
    closed_data: str = ""
    # Tail of the teacher's messages the classifier sees, in characters.
    classifier_history_chars: int = Field(default=8000, ge=0)
    # Inbound checkpoints only: longer content reaches the classifier as its
    # head and tail with a note about the cut.
    classifier_content_chars: int = Field(default=12000, gt=0)
    # Outbound checkpoints only: content is never cut; longer content means
    # the check did not happen (``fail_mode``).
    classifier_max_outbound_chars: int = Field(default=60000, gt=0)
