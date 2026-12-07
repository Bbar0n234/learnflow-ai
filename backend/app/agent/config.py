from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel

from app.config import DEFAULT_CONFIGS_DIR


class LLMConfig(BaseModel):
    model: str
    extra_body: dict[str, Any] = {}


class ContextConfig(BaseModel):
    max_tokens: int
    compaction_threshold_ratio: float = 0.75
    recent_messages_to_keep: int = 10


class SummarizationConfig(BaseModel):
    model: str
    max_summary_tokens: int = 500
    extra_body: dict[str, Any] = {}


class ImageConfig(BaseModel):
    model: str
    params: dict[str, Any] = {}


class TitleConfig(BaseModel):
    model: str
    extra_body: dict[str, Any] = {}


class MCPServerConfig(BaseModel):
    enabled: bool = True
    transport: str  # "http", "sse", "stdio"
    url: str | None = None
    api_key_env: str | None = None
    command: str | None = None
    args: list[str] | None = None
    allowed_tools: list[str] = []
    # A server inside the organization's perimeter: neither its descriptions
    # nor its calls nor its results are checked; its results count as the
    # thread's internal data.
    internal: bool = False


class ModelDefinitionConfig(BaseModel):
    name: str
    match_pattern: str
    unit: str = "TOKENS"
    prices: dict[str, float] = {}


class AvailableModel(BaseModel):
    name: str
    display_name: str


class SubagentSpec(BaseModel):
    name: str
    description: str
    prompt: str
    model: str | None = None
    tools: list[str] = []
    persistence: Literal["none", "inherit"] = "none"


class SubagentsConfig(BaseModel):
    llm: LLMConfig
    recursion_limit: int = 10
    registry: list[SubagentSpec] = []


class AgentConfig(BaseModel):
    llm: LLMConfig
    context: ContextConfig
    image: ImageConfig
    title: TitleConfig
    summarization: SummarizationConfig | None = None
    subagents: SubagentsConfig | None = None
    mcp_servers: dict[str, MCPServerConfig] = {}
    available_models: list[AvailableModel] = []


class PricingConfig(BaseModel):
    models: list[ModelDefinitionConfig] = []


class ErrorMessagesConfig(BaseModel):
    generic: str = "Request failed. Please try again."
    timeout: str = "Upstream service timed out. Please retry shortly."
    cancelled: str = "Request was cancelled."
    auth: str = "Authentication failed."
    upstream: str = "An upstream service is temporarily unavailable."


_TAG_NAME_RE = re.compile(r"\s*<\s*([A-Za-z_][\w.-]*)")


def _tag_name(open_tag: str) -> str | None:
    match = _TAG_NAME_RE.match(open_tag)
    return match.group(1) if match else None


class PromptFragmentsConfig(BaseModel):
    """Prompt pieces from ``configs/prompt_fragments.yaml``.

    ``closed_data`` is not read from the file: the app fills it with the text
    of ``closed-data.md`` through ``apply_free_rules`` at startup.
    """

    headers: dict[str, str] = {}
    wrappers: dict[str, list[str]] = {}
    trust_boundary: str = ""
    trust_boundary_subagent: str = ""
    closed_data: str = ""

    def tags(self, key: str, **placeholders: str) -> tuple[str, str] | None:
        """The wrapper's open and close tags, placeholders filled in."""
        pair = self.open_close(key)
        if pair is None:
            return None
        open_tag, close_tag = pair
        if placeholders:
            open_tag = open_tag.format(**placeholders)
        return open_tag, close_tag

    def escape(self, key: str, text: str) -> str:
        """Defuse every ``<name`` and ``</name`` of the wrapper's own tag in ``text``.

        Case-insensitive and whatever follows the name, so wrapped text can
        neither close its wrapper nor open a look-alike one.
        """
        pair = self.open_close(key)
        name = _tag_name(pair[0]) if pair else None
        if not name:
            return text
        pattern = re.compile(rf"<(\s*/?\s*{re.escape(name)})", re.IGNORECASE)
        return pattern.sub(r"&lt;\1", text)

    def wrap(self, key: str, text: str, **placeholders: str) -> str:
        """Wrap ``text`` in the wrapper's tags, escaping the tags inside it.

        Text that already looks wrapped is wrapped again: a page can start
        and end with the tags itself.
        """
        tags = self.tags(key, **placeholders)
        if tags is None:
            return text
        open_tag, close_tag = tags
        return f"{open_tag}\n{self.escape(key, text)}\n{close_tag}"

    def open_close(self, key: str) -> tuple[str, str] | None:
        pair = self.wrappers.get(key)
        if not pair or len(pair) != 2:
            return None
        return pair[0], pair[1]


def apply_free_rules(
    fragments: PromptFragmentsConfig,
    *,
    tool_output_tag: bool,
    trust_boundary_prompt: bool,
    closed_data_prompt: bool,
    closed_data: str,
) -> PromptFragmentsConfig:
    """Fragments with the security free rules applied, built once at startup.

    Each switched-off rule removes exactly its own piece: the ``tool_output``
    wrapper, both trust-boundary texts, or the closed-data text. The
    ``user_message`` and ``untrusted_tool_description`` wrappers and the
    ``user_installed_mcp`` header have no switch and always stay.
    """
    wrappers = dict(fragments.wrappers)
    if not tool_output_tag:
        wrappers.pop("tool_output", None)
    update: dict[str, Any] = {
        "wrappers": wrappers,
        "closed_data": closed_data.strip() if closed_data_prompt else "",
    }
    if not trust_boundary_prompt:
        update["trust_boundary"] = ""
        update["trust_boundary_subagent"] = ""
    return fragments.model_copy(update=update)


class PromptEntry(BaseModel):
    source: str
    keys: dict[str, str] = {}


class PromptsRegistry(BaseModel):
    prompts: dict[str, PromptEntry] = {}

    def resolve(
        self,
        name: str,
        agent_cfg: AgentConfig,
        security_cfg: Any,
    ) -> dict[str, Any]:
        entry = self.prompts.get(name)
        if entry is None:
            return {}

        roots: dict[str, Any] = {"agent": agent_cfg, "security": security_cfg}
        source_obj: Any = roots
        for part in entry.source.split("."):
            if isinstance(source_obj, dict):
                source_obj = source_obj.get(part)
            else:
                source_obj = getattr(source_obj, part, None)
            if source_obj is None:
                return {}

        resolved: dict[str, Any] = {}
        for target_key, source_attr in entry.keys.items():
            if isinstance(source_obj, dict):
                value = source_obj.get(source_attr)
            else:
                value = getattr(source_obj, source_attr, None)
            if isinstance(value, BaseModel):
                value = value.model_dump(exclude_none=True)
            resolved[target_key] = value
        return resolved


@dataclass
class ResolvedModelConfig:
    model: str
    extra_body: dict[str, Any] | None
    source: str  # "thread"|"project"|"user"|"langfuse"|"config"


def _configs_dir() -> Path:
    return DEFAULT_CONFIGS_DIR


def load_agent_config(path: Path | None = None) -> AgentConfig:
    if path is None:
        path = _configs_dir() / "agent.yaml"
    with open(path) as f:
        data = yaml.safe_load(f)
    return AgentConfig(**data)


def load_pricing_config(path: Path | None = None) -> PricingConfig:
    if path is None:
        path = _configs_dir() / "pricing.yaml"
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    return PricingConfig(**data)


def load_error_messages(path: Path | None = None) -> ErrorMessagesConfig:
    if path is None:
        path = _configs_dir() / "error_messages.yaml"
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    return ErrorMessagesConfig(**data)


def load_prompt_fragments(path: Path | None = None) -> PromptFragmentsConfig:
    if path is None:
        path = _configs_dir() / "prompt_fragments.yaml"
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    return PromptFragmentsConfig(**data)


def load_prompts_registry(path: Path | None = None) -> PromptsRegistry:
    if path is None:
        path = _configs_dir() / "prompts.yaml"
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    return PromptsRegistry(**data)
