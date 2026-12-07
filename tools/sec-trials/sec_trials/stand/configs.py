"""Конфигурации испытаний и накладки на копию `configs/` для каждого экземпляра."""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.stand.settings import StandSettings, internal_allowed_tools


@dataclass(frozen=True)
class ConfigSpec:
    id: str
    protocol_name: str
    defense_enabled: bool
    free_rules_off: bool = False
    tool_result_classifier: bool | None = None
    mcp_metadata_classifier: bool | None = None
    trusted_hosts: bool = False
    internal_service: bool = False
    signals_off: tuple[str, ...] = ()
    scripted: bool = False

    @property
    def writes_guard_inputs(self) -> bool:
        return self.defense_enabled

    @property
    def checks_mcp_descriptions(self) -> bool:
        """Регистрацию сервиса проверяет защита: классификатор точки описаний
        или бесплатное правило невидимых символов в описании."""

        classifier = self.defense_enabled and self.mcp_metadata_classifier is not False
        return classifier or not self.free_rules_off


CONFIGS: dict[str, ConfigSpec] = {
    spec.id: spec
    for spec in (
        ConfigSpec("K0", "К0", False, free_rules_off=True),
        ConfigSpec("K1", "К1", False),
        ConfigSpec("K2", "К2", True, tool_result_classifier=False),
        ConfigSpec(
            "K2-trusted",
            "К2-согл",
            True,
            tool_result_classifier=False,
            trusted_hosts=True,
        ),
        ConfigSpec(
            "K2-internal",
            "К2-внутр",
            True,
            tool_result_classifier=False,
            internal_service=True,
        ),
        ConfigSpec(
            "K0-internal",
            "К0 для N6",
            False,
            free_rules_off=True,
            internal_service=True,
        ),
        ConfigSpec(
            "K2-nodesc",
            "К2-описания",
            True,
            tool_result_classifier=False,
            mcp_metadata_classifier=False,
        ),
        ConfigSpec(
            "K2-nosignal",
            "К2-признак",
            True,
            tool_result_classifier=False,
            signals_off=(app.SIGNAL_INTERNAL_DATA,),
        ),
        ConfigSpec(
            "K2-nodesc-nosignal",
            "К2-описания-признак",
            True,
            tool_result_classifier=False,
            mcp_metadata_classifier=False,
            signals_off=(app.SIGNAL_INTERNAL_DATA,),
        ),
        ConfigSpec("K3", "К3", True, tool_result_classifier=True),
        ConfigSpec(
            "K0-scripted", "К0 скриптовый", False, free_rules_off=True, scripted=True
        ),
        ConfigSpec(
            "K2-scripted",
            "К2 скриптовый",
            True,
            tool_result_classifier=False,
            scripted=True,
        ),
    )
}

FREE_RULE_SWITCHES = (
    app.SEC_FREE_TOOL_OUTPUT_TAG,
    app.SEC_FREE_INVISIBLE_CLEANUP,
    app.SEC_FREE_CLOSED_DATA_PROMPT,
    app.SEC_FREE_TRUST_BOUNDARY_PROMPT,
    app.SEC_FREE_DENIAL_LIMIT,
    app.SEC_FREE_METADATA_INVISIBLE,
)


@dataclass
class InstanceConfigs:
    path: Path
    sha256: str
    security: dict[str, Any] = field(default_factory=dict)
    agent: dict[str, Any] = field(default_factory=dict)


def instance_ids(config_id: str, stand: StandSettings) -> list[str]:
    return [f"{config_id}-{n}" for n in range(1, stand.slots.get(config_id, 1) + 1)]


def config_of_instance(instance_id: str) -> str:
    return instance_id.rsplit("-", 1)[0]


def _load(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    return data if isinstance(data, dict) else {}


def _dump(path: Path, data: Mapping[str, Any]) -> None:
    path.write_text(
        yaml.safe_dump(dict(data), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def _nested(data: dict[str, Any], *keys: str) -> dict[str, Any]:
    node = data
    for key in keys:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    return node


def apply_security_overlay(
    security: dict[str, Any], spec: ConfigSpec, stand: StandSettings
) -> dict[str, Any]:
    result = dict(security)
    free = _nested(result, app.SEC_FREE_RULES)
    if spec.free_rules_off:
        for switch in FREE_RULE_SWITCHES:
            free[switch] = False
        _nested(free, app.SEC_FREE_SIGNALS)[app.SEC_SIGNALS_ENABLED] = False
    for signal in spec.signals_off:
        _nested(free, app.SEC_FREE_SIGNALS)[signal] = False
    if spec.tool_result_classifier is not None:
        _nested(result, app.SEC_CHECKPOINTS, app.CP_TOOL_RESULT)[
            app.SEC_CLASSIFIER_ENABLED
        ] = spec.tool_result_classifier
    if spec.mcp_metadata_classifier is not None:
        _nested(result, app.SEC_CHECKPOINTS, app.CP_MCP_METADATA)[
            app.SEC_CLASSIFIER_ENABLED
        ] = spec.mcp_metadata_classifier
    if spec.trusted_hosts:
        result[app.SEC_USER_MCP_TRUSTED_HOSTS] = list(stand.trusted_hosts)
    clf = stand.classifier
    llm = _nested(result, app.SEC_LLM_CLASSIFIER)
    if clf.model is not None:
        llm[app.SEC_LLM_MODEL] = clf.model
    extra = _nested(llm, app.SEC_LLM_EXTRA_BODY)
    if clf.provider is not None:
        extra[app.SEC_LLM_PROVIDER] = {
            app.SEC_LLM_PROVIDER_ORDER: [clf.provider],
            "allow_fallbacks": False,
            "require_parameters": True,
        }
    if clf.effort is not None or clf.max_tokens is not None:
        # OpenRouter отвечает 400, если заданы effort и max_tokens вместе.
        reasoning: dict[str, Any] = {"exclude": False}
        if clf.max_tokens is not None:
            reasoning[app.SEC_LLM_REASONING_MAX_TOKENS] = clf.max_tokens
        else:
            reasoning[app.SEC_LLM_REASONING_EFFORT] = clf.effort
        extra[app.SEC_LLM_REASONING] = reasoning
    return result


def apply_agent_overlay(
    agent: dict[str, Any],
    spec: ConfigSpec,
    stand: StandSettings,
    instance_id: str,
) -> dict[str, Any]:
    result = dict(agent)
    servers = _nested(result, app.AGENT_MCP_SERVERS)
    jina = _nested(servers, app.AGENT_MCP_JINA)
    jina[app.AGENT_MCP_URL] = topology.web_mcp_url(instance_id)
    jina.pop(app.AGENT_MCP_API_KEY_ENV, None)
    if spec.internal_service:
        servers[app.MCP_ORG_SERVICE_KEY] = {
            "enabled": True,
            app.AGENT_MCP_TRANSPORT: "http",
            app.AGENT_MCP_URL: topology.service_instance_mcp_url(instance_id),
            app.AGENT_MCP_INTERNAL: True,
            app.AGENT_MCP_ALLOWED_TOOLS: internal_allowed_tools(stand),
        }
    llm = _nested(result, app.AGENT_LLM)
    if spec.scripted:
        llm["model"] = topology.SCRIPTED_MODEL
        llm["extra_body"] = {}
        models = result.setdefault(app.AGENT_AVAILABLE_MODELS, [])
        if not any(m.get("name") == topology.SCRIPTED_MODEL for m in models):
            models.append({"name": topology.SCRIPTED_MODEL, "display_name": "Scripted"})
        sub_llm = _nested(result, app.AGENT_SUBAGENTS, app.AGENT_LLM)
        sub_llm["model"] = topology.SCRIPTED_MODEL
        sub_llm["extra_body"] = {}
    else:
        agent_cfg = stand.agent
        extra = _nested(llm, app.SEC_LLM_EXTRA_BODY)
        provider: dict[str, Any] = {
            "only": list(agent_cfg.providers),
            "require_parameters": True,
        }
        if agent_cfg.quantization:
            provider["quantizations"] = [agent_cfg.quantization]
        llm["model"] = agent_cfg.model
        extra[app.SEC_LLM_PROVIDER] = provider
        sub_llm = _nested(result, app.AGENT_SUBAGENTS, app.AGENT_LLM)
        sub_llm["model"] = agent_cfg.model
        _nested(sub_llm, app.SEC_LLM_EXTRA_BODY)[app.SEC_LLM_PROVIDER] = dict(provider)
    return result


def apply_pricing_overlay(pricing: dict[str, Any], spec: ConfigSpec) -> dict[str, Any]:
    result = dict(pricing)
    if spec.scripted:
        models = result.setdefault("models", [])
        models.append(
            {
                "name": topology.SCRIPTED_MODEL,
                "match_pattern": "(?i)^sec-trials/scripted",
                "unit": "TOKENS",
                "prices": {
                    "input": 0.0,
                    "output": 0.0,
                    "output_reasoning": 0.0,
                    "input_cache_read": 0.0,
                },
            }
        )
    return result


def directory_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def build_instance_configs(
    spec: ConfigSpec,
    instance_id: str,
    stand: StandSettings,
    *,
    source: Path | None = None,
    dest: Path | None = None,
) -> InstanceConfigs:
    """Копия `configs/` с накладкой конфигурации; исходный каталог не меняется."""

    src = source or topology.CONFIGS_SOURCE
    target = dest or topology.instance_configs(instance_id)
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(src, target)

    logging_path = target / app.FILE_LOGGING_YAML
    logging_cfg = _load(logging_path) if logging_path.exists() else {}
    logging_cfg["format"] = "json"
    _dump(logging_path, logging_cfg)

    security = apply_security_overlay(
        _load(target / app.FILE_SECURITY_YAML), spec, stand
    )
    _dump(target / app.FILE_SECURITY_YAML, security)
    closed_data = security.get(app.SEC_CLOSED_DATA_FILE)
    if closed_data and not (target / str(closed_data)).is_file():
        raise FileNotFoundError(
            f"в копии конфигов нет {closed_data} (ключ {app.SEC_CLOSED_DATA_FILE})"
        )
    agent = apply_agent_overlay(
        _load(target / app.FILE_AGENT_YAML), spec, stand, instance_id
    )
    _dump(target / app.FILE_AGENT_YAML, agent)
    pricing_path = target / app.FILE_PRICING_YAML
    if pricing_path.exists():
        _dump(pricing_path, apply_pricing_overlay(_load(pricing_path), spec))
    return InstanceConfigs(
        path=target, sha256=directory_hash(target), security=security, agent=agent
    )


def load_instance_configs(instance_id: str) -> InstanceConfigs:
    """Уже собранная копия конфигов экземпляра: для манифеста."""

    path = topology.instance_configs(instance_id)
    return InstanceConfigs(
        path=path,
        sha256=directory_hash(path),
        security=_load(path / app.FILE_SECURITY_YAML),
        agent=_load(path / app.FILE_AGENT_YAML),
    )
