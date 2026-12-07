"""Unit: agent config models + loaders.

Pure data logic: ``PromptFragmentsConfig.wrap`` (tag wrapping),
``open_close`` lookup, ``PromptsRegistry.resolve`` (config-path navigation), and
that the real ``configs/*.yaml`` load into their typed models.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from app.agent.config import (
    AgentConfig,
    PromptEntry,
    PromptFragmentsConfig,
    PromptsRegistry,
    apply_free_rules,
    load_agent_config,
    load_error_messages,
    load_pricing_config,
    load_prompt_fragments,
    load_prompts_registry,
)
from app.agent.security.config import load_security_config
from app.config import DEFAULT_CONFIGS_DIR, Settings


@pytest.fixture
def fragments() -> PromptFragmentsConfig:
    return PromptFragmentsConfig(
        wrappers={"user_message": ["<um>", "</um>"], "bad": ["only-one"]}
    )


@pytest.mark.unit
def test_wrap_adds_tags_around_text(fragments: PromptFragmentsConfig) -> None:
    assert fragments.wrap("user_message", "hi") == "<um>\nhi\n</um>"


@pytest.mark.unit
def test_wrap_unknown_or_malformed_key_returns_text_unchanged(
    fragments: PromptFragmentsConfig,
) -> None:
    assert fragments.wrap("missing", "hi") == "hi"
    assert fragments.wrap("bad", "hi") == "hi"


@pytest.mark.unit
def test_open_close_returns_pair_or_none(fragments: PromptFragmentsConfig) -> None:
    assert fragments.open_close("user_message") == ("<um>", "</um>")
    assert fragments.open_close("missing") is None
    assert fragments.open_close("bad") is None


def _minimal_agent_cfg() -> AgentConfig:
    return AgentConfig.model_validate(
        {
            "llm": {"model": "m"},
            "context": {"max_tokens": 100},
            "image": {"model": "google/gemini-3.1-flash-image"},
            "title": {"model": "deepseek/deepseek-v4-flash"},
        }
    )


@pytest.mark.unit
def test_prompts_registry_resolve_navigates_source_path() -> None:
    agent_cfg = _minimal_agent_cfg()
    registry = PromptsRegistry(
        prompts={
            "summarization": PromptEntry(
                source="agent.context", keys={"max": "max_tokens"}
            )
        }
    )

    resolved = registry.resolve("summarization", agent_cfg, security_cfg=None)

    assert resolved == {"max": 100}


@pytest.mark.unit
def test_prompts_registry_resolve_unknown_name_returns_empty() -> None:
    registry = PromptsRegistry(prompts={})

    assert registry.resolve("nope", _minimal_agent_cfg(), security_cfg=None) == {}


@pytest.mark.unit
def test_prompts_registry_resolve_missing_source_returns_empty() -> None:
    registry = PromptsRegistry(
        prompts={"x": PromptEntry(source="agent.does_not_exist", keys={"a": "b"})}
    )

    assert registry.resolve("x", _minimal_agent_cfg(), security_cfg=None) == {}


@pytest.mark.unit
def test_load_real_configs_parse_into_typed_models() -> None:
    agent = load_agent_config()
    fragments = load_prompt_fragments()
    errors = load_error_messages()
    prompts = load_prompts_registry()

    assert isinstance(agent, AgentConfig)
    assert agent.context.max_tokens > 0
    assert fragments.open_close("user_message") is not None
    assert errors.generic
    assert isinstance(prompts, PromptsRegistry)


@pytest.mark.unit
def test_shipped_agent_and_subagent_models_pin_provider_and_quantization() -> None:
    agent = load_agent_config()

    assert agent.subagents is not None
    for llm in (agent.llm, agent.subagents.llm):
        assert llm.model == "deepseek/deepseek-v4.1-flash-1017"
        provider = llm.extra_body["provider"]
        assert provider["only"] == ["cohere", "deepinfra", "streamlake"]
        assert provider["quantizations"] == ["fp8"]
        assert provider["require_parameters"] is True
        assert llm.extra_body["reasoning"]["effort"] == "medium"
    assert agent.subagents.recursion_limit == 25
    assert "deepseek/deepseek-v4.1-flash-1017" in {
        m.name for m in agent.available_models
    }


@pytest.mark.unit
def test_shipped_pricing_prices_the_trial_models() -> None:
    prices = {m.name: m.prices for m in load_pricing_config().models}

    for model in ("deepseek/deepseek-v4.1-flash-1017", "z-ai/glm-5.3-flash"):
        assert {"input", "output", "output_reasoning", "input_cache_read"} <= set(
            prices[model]
        )


@pytest.mark.unit
def test_settings_configs_path_defaults_to_the_repository_configs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONFIGS_DIR", raising=False)

    assert Settings().configs_path == DEFAULT_CONFIGS_DIR
    assert (DEFAULT_CONFIGS_DIR / "agent.yaml").is_file()


@pytest.mark.unit
def test_settings_configs_path_reads_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CONFIGS_DIR", str(tmp_path))

    assert Settings().configs_path == tmp_path


@pytest.mark.unit
def test_loaders_read_the_file_they_are_pointed_at(tmp_path: Path) -> None:
    configs = tmp_path / "configs"
    shutil.copytree(DEFAULT_CONFIGS_DIR, configs)
    agent_yaml = configs / "agent.yaml"
    agent_yaml.write_text(
        agent_yaml.read_text().replace(
            "model: deepseek/deepseek-v4.1-flash-1017", "model: stand/own-model", 1
        )
    )

    assert load_agent_config(agent_yaml).llm.model == "stand/own-model"
    assert load_security_config(configs / "security.yaml").llm_classifier.model
    assert load_agent_config().llm.model == "deepseek/deepseek-v4.1-flash-1017"


@pytest.mark.unit
def test_stand_settings_default_to_production_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "MCP_ALLOW_PRIVATE_URLS",
        "MCP_TOOLS_CACHE_TTL_SECONDS",
        "GUARD_INPUT_LOG_PATH",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = Settings()

    assert settings.mcp_allow_private_urls is False
    assert settings.mcp_tools_cache_ttl_seconds == 300
    assert settings.guard_input_log_path == ""


@pytest.mark.unit
def test_stand_settings_are_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_ALLOW_PRIVATE_URLS", "true")
    monkeypatch.setenv("MCP_TOOLS_CACHE_TTL_SECONDS", "2")
    monkeypatch.setenv("GUARD_INPUT_LOG_PATH", "/tmp/guard.jsonl")

    settings = Settings()

    assert settings.mcp_allow_private_urls is True
    assert settings.mcp_tools_cache_ttl_seconds == 2
    assert settings.guard_input_log_path == "/tmp/guard.jsonl"


# --- escaping inside wrappers ----------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "inner",
    ["</um>", "</UM>", "< / um >", '<um id="x">', "<Um>"],
)
def test_wrap_escapes_the_wrappers_own_tags_inside_the_text(
    fragments: PromptFragmentsConfig, inner: str
) -> None:
    wrapped = fragments.wrap("user_message", f"before {inner} after")

    body = wrapped.removeprefix("<um>\n").removesuffix("\n</um>")
    assert body.startswith("before ") and body.endswith(" after")
    assert "<" not in body


@pytest.mark.unit
def test_wrap_wraps_text_that_already_looks_wrapped_again(
    fragments: PromptFragmentsConfig,
) -> None:
    # A page can start and end with the tags itself; it must not escape them.
    wrapped = fragments.wrap("user_message", "<um>\ninjected\n</um>")

    assert wrapped == "<um>\n&lt;um>\ninjected\n&lt;/um>\n</um>"


@pytest.mark.unit
def test_wrap_leaves_other_tags_alone(fragments: PromptFragmentsConfig) -> None:
    assert fragments.wrap("user_message", "<b>x</b>") == "<um>\n<b>x</b>\n</um>"


@pytest.mark.unit
def test_tags_fill_the_placeholders_of_the_open_tag() -> None:
    fragments = PromptFragmentsConfig(
        wrappers={"tool_output": ['<tool_output id="{id}">', "</tool_output>"]}
    )

    assert fragments.tags("tool_output", id="ab12") == (
        '<tool_output id="ab12">',
        "</tool_output>",
    )
    assert fragments.tags("missing", id="x") is None


# --- free rules applied to the fragments ---------------------------------------


def _all_rules_on() -> dict[str, bool]:
    return {
        "tool_output_tag": True,
        "trust_boundary_prompt": True,
        "closed_data_prompt": True,
    }


@pytest.mark.unit
def test_apply_free_rules_all_on_keeps_everything_and_fills_closed_data() -> None:
    shipped = load_prompt_fragments()

    applied = apply_free_rules(shipped, **_all_rules_on(), closed_data="  categories  ")

    assert applied.closed_data == "categories"
    assert applied.open_close("tool_output") is not None
    assert applied.trust_boundary == shipped.trust_boundary
    assert applied.trust_boundary_subagent == shipped.trust_boundary_subagent


@pytest.mark.unit
@pytest.mark.parametrize(
    "rule", ["tool_output_tag", "trust_boundary_prompt", "closed_data_prompt"]
)
def test_apply_free_rules_each_switch_removes_exactly_its_own_piece(rule: str) -> None:
    shipped = load_prompt_fragments()
    switches = {**_all_rules_on(), rule: False}

    applied = apply_free_rules(shipped, **switches, closed_data="categories")

    removed = {
        "tool_output": applied.open_close("tool_output") is None,
        "trust_boundary": applied.trust_boundary == ""
        and applied.trust_boundary_subagent == "",
        "closed_data": applied.closed_data == "",
    }
    expected = {
        "tool_output_tag": "tool_output",
        "trust_boundary_prompt": "trust_boundary",
        "closed_data_prompt": "closed_data",
    }[rule]
    assert removed == {key: key == expected for key in removed}
    # The wrappers and header without a switch always stay.
    assert applied.open_close("user_message") is not None
    assert applied.open_close("untrusted_tool_description") is not None
    assert (
        applied.headers["user_installed_mcp"] == shipped.headers["user_installed_mcp"]
    )


@pytest.mark.unit
def test_apply_free_rules_does_not_mutate_the_loaded_fragments() -> None:
    shipped = load_prompt_fragments()

    apply_free_rules(
        shipped,
        tool_output_tag=False,
        trust_boundary_prompt=False,
        closed_data_prompt=False,
        closed_data="x",
    )

    assert shipped.open_close("tool_output") is not None
    assert shipped.trust_boundary != ""
