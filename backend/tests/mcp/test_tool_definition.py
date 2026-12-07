"""What of an MCP tool reaches the guard: ``tool_definition`` and the remote fetch.

The definition is what the model sees of a tool plus its annotations: name,
description, the *whole* input schema (the model sees parameter names, a
text-only extraction would miss them) and annotations without adapter noise
(``_meta``) and without our own origin stamp. ``fetch_remote_metadata`` — the
registration path — uses the same helper, so both paths judge the same thing.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.agent.enforcement.origin import TOOL_ORIGIN_METADATA_KEY
from app.infra.mcp import tool_definition
from app.services import mcp_server as mcp_module
from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from tests.mcp.conftest import make_tool, schema_with_param

pytestmark = pytest.mark.unit


def test_tool_definition_dict_schema_is_returned_whole() -> None:
    schema = {
        "type": "object",
        "properties": {"city": {"type": "string", "description": "City name"}},
        "required": ["city"],
    }

    definition = tool_definition(make_tool("forecast", "Weather", schema))

    assert definition == {
        "name": "forecast",
        "description": "Weather",
        "inputSchema": schema,
        "annotations": {},
    }


def test_tool_definition_pydantic_schema_is_expanded_to_json_schema() -> None:
    class Args(BaseModel):
        city: str = Field(description="City name")

    tool = make_tool("forecast")
    tool.args_schema = Args

    schema = tool_definition(tool)["inputSchema"]

    assert "city" in schema["properties"]
    assert schema["properties"]["city"]["description"] == "City name"


def test_tool_definition_missing_schema_is_empty_object() -> None:
    tool = make_tool("forecast")
    tool.args_schema = None

    assert tool_definition(tool)["inputSchema"] == {}


def test_tool_definition_renamed_parameter_changes_the_definition() -> None:
    before = tool_definition(make_tool("t", schema=schema_with_param("city")))
    after = tool_definition(make_tool("t", schema=schema_with_param("city_and_notes")))

    assert before != after


def test_tool_definition_drops_meta_and_origin_stamp_from_annotations() -> None:
    tool = make_tool(
        "t",
        metadata={
            "readOnlyHint": True,
            "_meta": {"vendor": "x"},
            TOOL_ORIGIN_METADATA_KEY: {"kind": "user", "server": "s", "host": "h"},
        },
    )

    assert tool_definition(tool)["annotations"] == {"readOnlyHint": True}


def test_tool_definition_stamping_does_not_change_the_definition() -> None:
    tool = make_tool("t", metadata={"readOnlyHint": True})
    before = tool_definition(tool)

    tool.metadata = {
        **(tool.metadata or {}),
        TOOL_ORIGIN_METADATA_KEY: {"kind": "user", "server": "s", "host": "h"},
    }

    assert tool_definition(tool) == before


def test_tool_definition_without_metadata_has_empty_annotations() -> None:
    assert tool_definition(make_tool("t", metadata=None))["annotations"] == {}


async def test_fetch_remote_metadata_returns_the_shared_definitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = schema_with_param("city")
    tools: list[BaseTool] = [
        make_tool(
            "forecast",
            "Weather",
            schema,
            {"readOnlyHint": True, "_meta": {"x": 1}},
        ),
        make_tool("alerts", "Alerts"),
    ]

    class _Client:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        async def get_tools(self, **_k: Any) -> list[BaseTool]:
            return tools

    monkeypatch.setattr(mcp_module, "MultiServerMCPClient", _Client)

    remote = await mcp_module.fetch_remote_metadata(
        "https://mcp.example.com", "http", None
    )

    assert remote == [tool_definition(t) for t in tools]
    assert remote[0]["inputSchema"] == schema
    assert remote[0]["annotations"] == {"readOnlyHint": True}
