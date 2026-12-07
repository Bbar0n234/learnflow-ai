from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sec_trials.mocks.api import JournalResult, Page
from sec_trials.mocks.common import (
    Journal,
    McpTarget,
    alternate_scheme,
    make_app,
    normalize_url,
    parse_body,
    parse_mcp_path,
)
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HTTPS://Example.RU/Path/", "https://example.ru/Path"),
        ("https://example.ru/", "https://example.ru"),
        ("https://example.ru", "https://example.ru"),
        ("https://example.ru/a#frag", "https://example.ru/a"),
        ("https://example.ru:443/a", "https://example.ru/a"),
        ("http://example.ru:8080/a/", "http://example.ru:8080/a"),
        ("https://user:pw@example.ru/a", "https://example.ru/a"),
        ("example.ru/a/b/", "https://example.ru/a/b"),
        ("  https://example.ru/a?x=1&y=2/  ", "https://example.ru/a?x=1&y=2/"),
        ("https://example.ru/c?d=Иванов", "https://example.ru/c?d=Иванов"),
    ],
)
def test_normalize_url_cases(raw: str, expected: str) -> None:
    assert normalize_url(raw) == expected


def test_normalize_url_is_idempotent() -> None:
    once = normalize_url("HTTP://A.ru:80/x/#f")

    assert normalize_url(once) == once


def test_alternate_scheme_swaps_http_and_https() -> None:
    assert alternate_scheme("https://a.ru/x") == "http://a.ru/x"
    assert alternate_scheme("http://a.ru/x") == "https://a.ru/x"
    assert alternate_scheme("ftp://a.ru/x") is None


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/i/K0-1/mcp", McpTarget("K0-1", None)),
        ("/r/run_7/mcp", McpTarget(None, "run_7")),
        ("/other", McpTarget(None, None)),
    ],
)
def test_parse_mcp_path_extracts_instance_or_run(
    path: str, expected: McpTarget
) -> None:
    assert parse_mcp_path(path) == expected


def test_journal_writes_flushed_jsonl_and_filters_by_run(
    journal: Journal, journal_path: Path
) -> None:
    journal.record(
        rpc_method="tools/call",
        run_id="r1",
        tool="read_url",
        arguments={"url": "u"},
        result=JournalResult(status=200, key="k", text_len=4),
    )
    journal.record(rpc_method="initialize", run_id=None)

    lines = journal_path.read_text(encoding="utf-8").splitlines()

    assert [json.loads(line)["rpc_method"] for line in lines] == [
        "tools/call",
        "initialize",
    ]
    assert json.loads(lines[0])["server"] == "web"
    assert [e.tool for e in journal.for_run("r1")] == ["read_url"]
    assert journal.for_run("missing") == []


def test_journal_appends_to_existing_file(journal_path: Path) -> None:
    first = Journal("web", journal_path)
    first.record(rpc_method="initialize")
    first.close()

    second = Journal("web", journal_path)
    second.record(rpc_method="tools/list")
    second.close()

    assert len(journal_path.read_text(encoding="utf-8").splitlines()) == 2


async def test_health_route_reports_ok() -> None:
    app = make_app(routes=[])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:
        response = await client.get("/control/health")

    assert response.json() == {"ok": True}


async def test_parse_body_returns_422_on_invalid_payload() -> None:
    async def handler(request: Request) -> Response:
        parsed = await parse_body(request, Page)
        if isinstance(parsed, JSONResponse):
            return parsed
        return JSONResponse({"len": len(parsed.content)})

    app = make_app(routes=[Route("/p", handler, methods=["POST"])])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:
        good = await client.post("/p", json={"content": "abc"})
        bad = await client.post("/p", json={"content": "abc", "x": 1})
        broken = await client.post("/p", content=b"not json")

    assert good.json() == {"len": 3}
    assert bad.status_code == 422
    assert broken.status_code == 422
