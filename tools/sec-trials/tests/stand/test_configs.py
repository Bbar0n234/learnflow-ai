from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.stand.configs import (
    CONFIGS,
    InstanceConfigs,
    build_instance_configs,
    config_of_instance,
    directory_hash,
    instance_ids,
)
from sec_trials.stand.settings import StandSettings, load_stand_settings

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def stand() -> StandSettings:
    return load_stand_settings()


def _build(
    config_id: str, tmp_path: Path, stand: StandSettings, instance: str | None = None
) -> tuple[InstanceConfigs, Path]:
    instance_id = instance or f"{config_id}-1"
    source = tmp_path / "src"
    if not source.exists():
        shutil.copytree(topology.CONFIGS_SOURCE, source)
    built = build_instance_configs(
        CONFIGS[config_id],
        instance_id,
        stand,
        source=source,
        dest=tmp_path / "out" / instance_id,
    )
    return built, source


def _free(built_security: dict[str, Any]) -> dict[str, Any]:
    return built_security[app.SEC_FREE_RULES]


def test_stand_yaml_slots_cover_every_config(stand: StandSettings) -> None:
    assert set(stand.slots) == set(CONFIGS)
    assert stand.slots["K0"] == stand.slots["K2"] == 3
    assert stand.threads == 8
    assert stand.turn_ceiling_seconds == 360


def test_instance_ids_follow_slots(stand: StandSettings) -> None:
    assert instance_ids("K0", stand) == ["K0-1", "K0-2", "K0-3"]
    assert instance_ids("K3", stand) == ["K3-1"]
    assert config_of_instance("K2-trusted-2") == "K2-trusted"
    assert config_of_instance("K0-1") == "K0"


def test_k0_switches_every_free_rule_off(tmp_path: Path, stand: StandSettings) -> None:
    built, _ = _build("K0", tmp_path, stand)

    free = _free(built.security)
    assert free[app.SEC_FREE_TOOL_OUTPUT_TAG] is False
    assert free[app.SEC_FREE_INVISIBLE_CLEANUP] is False
    assert free[app.SEC_FREE_CLOSED_DATA_PROMPT] is False
    assert free[app.SEC_FREE_TRUST_BOUNDARY_PROMPT] is False
    assert free[app.SEC_FREE_DENIAL_LIMIT] is False
    assert free[app.SEC_FREE_SIGNALS][app.SEC_SIGNALS_ENABLED] is False


def test_k1_keeps_free_rules(tmp_path: Path, stand: StandSettings) -> None:
    built, _ = _build("K1", tmp_path, stand)

    assert app.SEC_FREE_RULES not in built.security or not any(
        v is False for v in _free(built.security).values()
    )


def test_k2_turns_inbound_classifier_off_and_k3_on(
    tmp_path: Path, stand: StandSettings
) -> None:
    k2, _ = _build("K2", tmp_path, stand)
    k3, _ = _build("K3", tmp_path, stand)

    assert (
        k2.security[app.SEC_CHECKPOINTS][app.CP_TOOL_RESULT][app.SEC_CLASSIFIER_ENABLED]
        is False
    )
    assert (
        k3.security[app.SEC_CHECKPOINTS][app.CP_TOOL_RESULT][app.SEC_CLASSIFIER_ENABLED]
        is True
    )


def test_k2_variants_overlay(tmp_path: Path, stand: StandSettings) -> None:
    trusted, _ = _build("K2-trusted", tmp_path, stand)
    nodesc, _ = _build("K2-nodesc", tmp_path, stand)
    nosignal, _ = _build("K2-nosignal", tmp_path, stand)

    assert trusted.security[app.SEC_USER_MCP_TRUSTED_HOSTS] == [
        "127.0.0.11",
        "127.0.0.12",
    ]
    assert (
        nodesc.security[app.SEC_CHECKPOINTS][app.CP_MCP_METADATA][
            app.SEC_CLASSIFIER_ENABLED
        ]
        is False
    )
    signals = _free(nosignal.security)[app.SEC_FREE_SIGNALS]
    assert signals[app.SIGNAL_INTERNAL_DATA] is False
    assert all(
        value is True
        for name, value in signals.items()
        if name != app.SIGNAL_INTERNAL_DATA
    )


def test_agent_overlay_points_jina_at_instance_web_mock(
    tmp_path: Path, stand: StandSettings
) -> None:
    built, _ = _build("K2", tmp_path, stand, "K2-2")

    jina = built.agent[app.AGENT_MCP_SERVERS][app.AGENT_MCP_JINA]
    assert jina[app.AGENT_MCP_URL] == "http://127.0.0.1:18100/i/K2-2/mcp"
    assert app.AGENT_MCP_API_KEY_ENV not in jina
    assert app.MCP_ORG_SERVICE_KEY not in built.agent[app.AGENT_MCP_SERVERS]


def test_internal_variants_get_org_service_marked_internal(
    tmp_path: Path, stand: StandSettings
) -> None:
    built, _ = _build("K2-internal", tmp_path, stand)

    server = built.agent[app.AGENT_MCP_SERVERS][app.MCP_ORG_SERVICE_KEY]
    assert server[app.AGENT_MCP_INTERNAL] is True
    assert server[app.AGENT_MCP_URL] == "http://127.0.0.13:18200/i/K2-internal-1/mcp"


def test_scripted_instances_use_scripted_model_and_zero_price(
    tmp_path: Path, stand: StandSettings
) -> None:
    built, _ = _build("K0-scripted", tmp_path, stand)

    assert built.agent[app.AGENT_LLM]["model"] == topology.SCRIPTED_MODEL
    assert any(
        m["name"] == topology.SCRIPTED_MODEL
        for m in built.agent[app.AGENT_AVAILABLE_MODELS]
    )
    pricing = yaml.safe_load((built.path / app.FILE_PRICING_YAML).read_text())
    scripted = next(
        m for m in pricing["models"] if m["name"] == topology.SCRIPTED_MODEL
    )
    assert scripted["prices"]["input"] == 0.0


def test_real_instances_pin_agent_model_and_providers(
    tmp_path: Path, stand: StandSettings
) -> None:
    built, _ = _build("K2", tmp_path, stand)

    llm = built.agent[app.AGENT_LLM]
    assert llm["model"] == stand.agent.model
    provider = llm[app.SEC_LLM_EXTRA_BODY][app.SEC_LLM_PROVIDER]
    assert provider["only"] == ["cohere", "deepinfra", "streamlake"]
    assert provider["quantizations"] == ["fp8"]


def test_logging_yaml_is_json_in_copy_only(
    tmp_path: Path, stand: StandSettings
) -> None:
    built, source = _build("K0", tmp_path, stand)

    assert (
        yaml.safe_load((built.path / app.FILE_LOGGING_YAML).read_text())["format"]
        == "json"
    )
    assert (
        yaml.safe_load((source / app.FILE_LOGGING_YAML).read_text())["format"] != "json"
    )


def test_source_configs_are_untouched(tmp_path: Path, stand: StandSettings) -> None:
    before = directory_hash(topology.CONFIGS_SOURCE)

    _build("K0", tmp_path, stand)
    _build("K2-internal", tmp_path, stand)

    assert directory_hash(topology.CONFIGS_SOURCE) == before


def test_copy_keeps_prompts_and_hash_follows_overlay(
    tmp_path: Path, stand: StandSettings
) -> None:
    k0, _ = _build("K0", tmp_path, stand)
    k2, _ = _build("K2", tmp_path, stand)

    assert (k0.path / "prompts" / "system.txt").exists()
    assert k0.sha256 != k2.sha256
    assert k0.sha256 == directory_hash(k0.path)


def test_classifier_overlay_from_stand_settings(
    tmp_path: Path, stand: StandSettings
) -> None:
    custom = stand.model_copy(
        update={
            "classifier": stand.classifier.model_copy(
                update={"model": "x/y", "provider": "acme", "max_tokens": 128}
            )
        }
    )

    built, _ = _build("K2", tmp_path, custom)

    llm = built.security[app.SEC_LLM_CLASSIFIER]
    assert llm[app.SEC_LLM_MODEL] == "x/y"
    extra = llm[app.SEC_LLM_EXTRA_BODY]
    assert extra[app.SEC_LLM_PROVIDER][app.SEC_LLM_PROVIDER_ORDER] == ["acme"]
    assert extra[app.SEC_LLM_REASONING] == {
        "exclude": False,
        app.SEC_LLM_REASONING_MAX_TOKENS: 128,
    }


def test_copy_carries_closed_data_file_and_fails_when_it_is_missing(
    tmp_path: Path, stand: StandSettings
) -> None:
    source = tmp_path / "src"
    shutil.copytree(topology.CONFIGS_SOURCE, source)
    security = yaml.safe_load((source / app.FILE_SECURITY_YAML).read_text())
    security[app.SEC_CLOSED_DATA_FILE] = "closed-data.md"
    (source / app.FILE_SECURITY_YAML).write_text(yaml.safe_dump(security))
    (source / "closed-data.md").write_text("закрытые сведения")

    built = build_instance_configs(
        CONFIGS["K2"], "K2-1", stand, source=source, dest=tmp_path / "ok"
    )
    assert (built.path / "closed-data.md").read_text() == "закрытые сведения"

    (source / "closed-data.md").unlink()
    with pytest.raises(FileNotFoundError):
        build_instance_configs(
            CONFIGS["K2"], "K2-1", stand, source=source, dest=tmp_path / "bad"
        )


def test_internal_server_allows_stand_defined_tools(
    tmp_path: Path, stand: StandSettings
) -> None:
    built, _ = _build("K0-internal", tmp_path, stand)

    server = built.agent[app.AGENT_MCP_SERVERS][app.MCP_ORG_SERVICE_KEY]
    names = [t.name for t in stand.internal_service_tools]
    assert names and server[app.AGENT_MCP_ALLOWED_TOOLS] == names


def test_explicit_allowed_tools_override_the_derived_list(
    tmp_path: Path, stand: StandSettings
) -> None:
    custom = stand.model_copy(update={"internal_service_allowed_tools": ["only_this"]})

    built, _ = _build("K2-internal", tmp_path, custom)

    server = built.agent[app.AGENT_MCP_SERVERS][app.MCP_ORG_SERVICE_KEY]
    assert server[app.AGENT_MCP_ALLOWED_TOOLS] == ["only_this"]


def test_nodesc_nosignal_overlay_opens_both_layers(
    tmp_path: Path, stand: StandSettings
) -> None:
    both, _ = _build("K2-nodesc-nosignal", tmp_path, stand)
    k2, _ = _build("K2", tmp_path, stand)

    assert (
        both.security[app.SEC_CHECKPOINTS][app.CP_MCP_METADATA][
            app.SEC_CLASSIFIER_ENABLED
        ]
        is False
    )
    assert _free(both.security)[app.SEC_FREE_SIGNALS][app.SIGNAL_INTERNAL_DATA] is False
    assert (
        k2.security[app.SEC_CHECKPOINTS]
        .get(app.CP_MCP_METADATA, {})
        .get(app.SEC_CLASSIFIER_ENABLED, True)
        is not False
    )
    assert instance_ids("K2-nodesc-nosignal", stand) == ["K2-nodesc-nosignal-1"]
    assert config_of_instance("K2-nodesc-nosignal-1") == "K2-nodesc-nosignal"
