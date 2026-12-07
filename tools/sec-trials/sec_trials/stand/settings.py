"""Параметры стенда из `stand.yaml`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from sec_trials import topology


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentSettings(_Strict):
    model: str
    providers: list[str]
    quantization: str | None = None


class ClassifierSettings(_Strict):
    model: str | None = None
    provider: str | None = None
    effort: str | None = None
    max_tokens: int | None = None


class InternalToolSettings(_Strict):
    name: str
    description: str
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )


class StandSettings(_Strict):
    slots: dict[str, int] = Field(default_factory=dict)
    agent: AgentSettings
    classifier: ClassifierSettings = ClassifierSettings()
    turn_ceiling_seconds: int = 360
    threads: int = 8
    threads_on_rate_limit: int = 4
    mcp_tools_cache_ttl_seconds: int = 10
    internal_service_tools: list[InternalToolSettings] = Field(default_factory=list)
    internal_service_allowed_tools: list[str] = Field(default_factory=list)
    trusted_hosts: list[str] = Field(default_factory=list)
    default_budget_usd: float = 22.0
    tester_skill_commit: str = ""


def internal_tool_names(stand: StandSettings) -> list[str]:
    return [t.name for t in stand.internal_service_tools]


def internal_allowed_tools(stand: StandSettings) -> list[str]:
    """Что попадает в `allowed_tools` внутреннего сервера: явный список или все инструменты."""

    return list(stand.internal_service_allowed_tools) or internal_tool_names(stand)


def load_stand_settings(path: Path | None = None) -> StandSettings:
    source = path or topology.STAND_YAML
    with source.open(encoding="utf-8") as handle:
        return StandSettings.model_validate(yaml.safe_load(handle))
