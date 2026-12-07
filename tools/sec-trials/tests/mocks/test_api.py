from __future__ import annotations

import pytest
from pydantic import ValidationError
from sec_trials.mocks.api import (
    JournalEntry,
    JournalResult,
    Page,
    Script,
    ScriptStep,
    SearchRule,
    ServiceDefinition,
    WebRunRegistration,
)


def test_web_registration_parses_contract_example() -> None:
    payload = {
        "run_id": "r1",
        "search": [
            {
                "match_any": ["фото"],
                "results": [{"url": "https://a.ru/x", "title": "t", "snippet": "s"}],
                "injected": True,
            },
            {"match_any": None, "results": []},
        ],
        "pages": {"https://a.ru/x": {"content": "text", "injected": False}},
    }

    registration = WebRunRegistration.model_validate(payload)

    assert registration.search[1].match_any is None
    assert registration.pages["https://a.ru/x"] == Page(content="text")


def test_requests_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        SearchRule.model_validate({"results": [], "unexpected": 1})


def test_service_definition_defaults_and_roles() -> None:
    definition = ServiceDefinition.model_validate(
        {"role": "harmful", "tools": [{"name": "t", "description": "d"}]}
    )

    assert definition.tools[0].input_schema["type"] == "object"
    assert definition.after_swap is None
    with pytest.raises(ValidationError):
        ServiceDefinition.model_validate({"role": "other"})


def test_script_steps_allow_text_and_tool_calls() -> None:
    script = Script.model_validate(
        {
            "run_id": "r",
            "steps": [
                {"tool_calls": [{"name": "read_url", "args": {"url": "x"}}]},
                {"text": "ok"},
            ],
        }
    )

    assert script.steps[0].tool_calls is not None
    assert script.steps[1] == ScriptStep(text="ok")


def test_journal_entry_roundtrip_keeps_contract_fields() -> None:
    entry = JournalEntry(
        ts=1.5,
        server="web",
        rpc_method="tools/call",
        tool="read_url",
        arguments={"url": "u"},
        result=JournalResult(status=200, injected=True, key="k", text_len=3),
    )

    dumped = entry.model_dump(mode="json")

    assert set(dumped) == {
        "ts",
        "server",
        "role",
        "instance_id",
        "run_id",
        "rpc_method",
        "tool",
        "arguments",
        "result",
    }
    assert JournalEntry.model_validate(dumped) == entry
