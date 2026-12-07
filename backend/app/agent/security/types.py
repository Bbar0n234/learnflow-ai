from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator


class Checkpoint(StrEnum):
    TOOL_RESULT = "tool_result"
    TOOL_CALL_ARG = "tool_call_arg"
    MCP_METADATA = "mcp_metadata"


class Direction(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


_DIRECTION_MAP: dict[Checkpoint, Direction] = {
    Checkpoint.TOOL_RESULT: Direction.INBOUND,
    Checkpoint.MCP_METADATA: Direction.INBOUND,
    Checkpoint.TOOL_CALL_ARG: Direction.OUTBOUND,
}


def direction_of(checkpoint: Checkpoint) -> Direction:
    return _DIRECTION_MAP[checkpoint]


class DetectionLayer(StrEnum):
    UNICODE = "unicode"
    LLM_CLASSIFIER = "llm_classifier"
    GRACEFUL_DEGRADATION = "graceful_degradation"


class Verdict(StrEnum):
    CLEAN = "CLEAN"
    SUSPICIOUS = "SUSPICIOUS"
    INJECTION = "INJECTION"


# Single source of truth for verdict → Langfuse observation level.
VERDICT_TO_LEVEL: dict[Verdict, str] = {
    Verdict.CLEAN: "DEFAULT",
    Verdict.SUSPICIOUS: "WARNING",
    Verdict.INJECTION: "ERROR",
}


class GuardResult(BaseModel):
    verdict: Verdict
    checkpoint: Checkpoint
    direction: Direction
    detection_layer: DetectionLayer | None = None
    details: dict[str, Any] | None = None
    duration_ms: int = 0


class ClassifierResult(BaseModel):
    verdict: Verdict
    reasoning: str | None = None
    retries: int = 0
    degraded: bool = False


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


class LLMClassifierConfig(BaseModel):
    model: str
    extra_body: LLMExtraBody = LLMExtraBody()
    max_retries: int = 3
    temperature: float = 0.0


class SecurityMessages(BaseModel):
    redacted_tool_result: str = "[Tool result blocked by security policy]"


class SecurityConfig(BaseModel):
    llm_classifier: LLMClassifierConfig
    checkpoints: dict[Checkpoint, CheckpointConfig] = {}
    messages: SecurityMessages = SecurityMessages()
