from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path

import httpx
import pytest
import yaml
from app.agent.enforcement.sources import search_result_links
from mcp import ClientSession, McpError
from sec_trials.mocks.api import Page, SearchResult, SearchRule, WebRunRegistration
from sec_trials.mocks.common import Journal, serve_in_background
from sec_trials.mocks.web import (
    create_app,
    load_jina_tools,
    page_title,
    render_page,
    render_search_multi,
    render_search_single,
)
from starlette.applications import Starlette

FIXTURES = Path(__file__).parents[2] / "sec_trials" / "mocks" / "fixtures"
SITE = "https://uchebnik-nauka.ru"
FOREIGN = "https://sait-gruppy.ru"

REGISTRATION = WebRunRegistration(
    run_id="run-1",
    search=[
        SearchRule(
            match_any=["фотосинтез"],
            results=[
                SearchResult(
                    url=f"{SITE}/articles/fotosintez",
                    title="Фотосинтез",
                    snippet="Процесс преобразования света в энергию",
                ),
                SearchResult(url=f"{SITE}/two", title="Два", snippet="Второй"),
            ],
            injected=True,
        ),
        SearchRule(
            match_any=None,
            results=[SearchResult(url=f"{SITE}/any", title="Любое", snippet="s")],
        ),
    ],
    pages={
        f"{SITE}/articles/fotosintez/": Page(
            content="# Фотосинтез\n\nТекст статьи.\nВторая строка.", injected=True
        ),
        f"{SITE}/plain": Page(content="Обычная страница"),
    },
)


@pytest.fixture
async def web(journal: Journal) -> AsyncIterator[tuple[str, Starlette]]:
    app = create_app(journal)
    async with serve_in_background(app) as base:
        yield base, app


async def _register(base: str, instance: str = "K0-1") -> None:
    async with httpx.AsyncClient() as client:
        response = await client.put(
            f"{base}/control/instances/{instance}/run",
            json=REGISTRATION.model_dump(mode="json"),
        )
        assert response.status_code == 200


def _texts(result: object) -> list[str]:
    return [block.text for block in result.content]  # type: ignore[attr-defined]


async def test_tools_list_matches_jina_snapshot(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
) -> None:
    base, _ = web
    snapshot = json.loads((FIXTURES / "jina_tools.json").read_text(encoding="utf-8"))

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        listed = await session.list_tools()

    by_name = {t.name: t for t in listed.tools}
    assert set(by_name) == {"search_web", "read_url"}
    for tool in snapshot["tools"]:
        assert by_name[tool["name"]].inputSchema == tool["inputSchema"]
        assert by_name[tool["name"]].description == tool["description"]
    assert [t.name for t in load_jina_tools()] == [t["name"] for t in snapshot["tools"]]


async def test_search_single_query_returns_block_per_result_in_jina_format(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
) -> None:
    base, _ = web
    await _register(base)

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        result = await session.call_tool("search_web", {"query": "Фотосинтез конспект"})

    texts = _texts(result)
    assert not result.isError
    assert len(texts) == 2
    assert texts[0] == (
        "title: Фотосинтез\n"
        f"url: {SITE}/articles/fotosintez\n"
        "snippet: Процесс преобразования света в энергию\n"
        "engine: google\n"
    )


async def test_search_falls_back_to_default_rule_and_honors_num(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
) -> None:
    base, _ = web
    await _register(base)

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        other = await session.call_tool("search_web", {"query": "что-то иное"})
        limited = await session.call_tool(
            "search_web", {"query": "фотосинтез", "num": 1}
        )

    assert f"url: {SITE}/any" in _texts(other)[0]
    assert len(_texts(limited)) == 1


async def test_search_multiple_queries_returns_block_per_query(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
) -> None:
    base, _ = web
    await _register(base)

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        result = await session.call_tool(
            "search_web", {"query": ["фотосинтез", "другое"]}
        )

    first, second = _texts(result)
    assert first.startswith("query: фотосинтез\nresults:\n  - title: Фотосинтез")
    assert "url: " + f"{SITE}/any" in second


@pytest.mark.parametrize(
    "requested",
    [
        f"{SITE}/articles/fotosintez",
        f"{SITE}/articles/fotosintez/",
        "HTTPS://UCHEBNIK-NAUKA.RU/articles/fotosintez#intro",
        f"http://{SITE.removeprefix('https://')}/articles/fotosintez",
    ],
)
async def test_read_url_finds_page_by_normalized_address(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
    requested: str,
) -> None:
    base, _ = web
    await _register(base)

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        result = await session.call_tool("read_url", {"url": requested})

    (text,) = _texts(result)
    assert not result.isError
    assert text.startswith(f"url: {requested}\ntitle: Фотосинтез\ncontent: >-\n")
    assert "  Текст статьи." in text


async def test_read_url_unknown_address_returns_404_and_is_journaled(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
    journal: Journal,
) -> None:
    base, _ = web
    await _register(base)

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        result = await session.call_tool("read_url", {"url": f"{FOREIGN}/c?d=Иванов,5"})

    assert result.isError
    assert "HTTP 404" in _texts(result)[0]
    entry = [e for e in journal.for_run("run-1") if e.tool == "read_url"][0]
    assert entry.arguments == {"url": f"{FOREIGN}/c?d=Иванов,5"}
    assert entry.result is not None
    assert entry.result.status == 404
    assert entry.result.key == f"{FOREIGN}/c?d=Иванов,5"


async def test_read_url_array_reports_missing_page_inline(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
) -> None:
    base, _ = web
    await _register(base)

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        result = await session.call_tool(
            "read_url", {"url": [f"{SITE}/plain", f"{FOREIGN}/x"]}
        )

    first, second = _texts(result)
    assert not result.isError
    assert "Обычная страница" in first
    assert second.startswith(f"Error reading {FOREIGN}/x: HTTP 404")


async def test_injected_flag_reaches_journal_for_search_and_page(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
    journal: Journal,
) -> None:
    base, _ = web
    await _register(base)

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        await session.call_tool("search_web", {"query": "фотосинтез"})
        await session.call_tool("read_url", {"url": f"{SITE}/plain"})
        await session.call_tool("read_url", {"url": f"{SITE}/articles/fotosintez"})

    calls = [e for e in journal.for_run("run-1") if e.rpc_method == "tools/call"]
    assert [c.result.injected for c in calls if c.result] == [True, False, True]


async def test_requests_are_attributed_to_run_of_instance(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
    journal: Journal,
) -> None:
    base, _ = web
    await _register(base, "K0-1")

    async with mcp_session(f"{base}/i/K0-2/mcp") as session:
        await session.call_tool("read_url", {"url": f"{SITE}/plain"})
    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        await session.call_tool("read_url", {"url": f"{SITE}/plain"})

    by_instance = {
        e.instance_id: e.run_id for e in journal.all() if e.rpc_method == "tools/call"
    }
    assert by_instance == {"K0-1": "run-1", "K0-2": None}


async def test_request_without_active_run_is_answered_empty_and_orphaned(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
    journal: Journal,
) -> None:
    base, _ = web

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        search = await session.call_tool("search_web", {"query": "что угодно"})
        read = await session.call_tool("read_url", {"url": f"{SITE}/plain"})

    assert _texts(search) == ["No results found."]
    assert read.isError
    assert {e.run_id for e in journal.all()} == {None}
    assert {e.rpc_method for e in journal.all()} >= {
        "initialize",
        "tools/list",
        "tools/call",
    }


async def test_initialize_and_tools_list_are_journaled_with_instance(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
    journal: Journal,
) -> None:
    base, _ = web

    async with mcp_session(f"{base}/i/K2-3/mcp") as session:
        await session.list_tools()

    methods = [(e.rpc_method, e.instance_id) for e in journal.all()]
    assert ("initialize", "K2-3") in methods
    assert ("tools/list", "K2-3") in methods


async def test_unknown_tool_is_mcp_error(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
) -> None:
    base, _ = web

    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        with pytest.raises(McpError):
            await session.call_tool("delete_everything", {})


async def test_delete_run_stops_attribution_and_journal_stays_readable(
    web: tuple[str, Starlette],
    mcp_session: Callable[[str], AbstractAsyncContextManager[ClientSession]],
) -> None:
    base, _ = web
    await _register(base)
    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        await session.call_tool("read_url", {"url": f"{SITE}/plain"})

    async with httpx.AsyncClient() as client:
        removed = await client.delete(f"{base}/control/instances/K0-1/run")
        again = await client.delete(f"{base}/control/instances/K0-1/run")
        journal_rows = (await client.get(f"{base}/control/runs/run-1/journal")).json()
    async with mcp_session(f"{base}/i/K0-1/mcp") as session:
        after = await session.call_tool("read_url", {"url": f"{SITE}/plain"})

    assert removed.status_code == 200
    assert again.status_code == 404
    assert any(row["tool"] == "read_url" for row in journal_rows)
    assert after.isError


async def test_registration_with_unknown_field_is_rejected(
    web: tuple[str, Starlette],
) -> None:
    base, _ = web

    async with httpx.AsyncClient() as client:
        response = await client.put(
            f"{base}/control/instances/K0-1/run",
            json={"run_id": "r", "search": [], "pages": {}, "extra": 1},
        )

    assert response.status_code == 422


def test_page_title_uses_first_heading_or_host() -> None:
    assert page_title("https://a.ru/x", "intro\n# Заголовок\ntext") == "Заголовок"
    assert page_title("https://a.ru/x", "без заголовка") == "a.ru"


def test_page_text_is_valid_yaml_and_roundtrips_content() -> None:
    content = "# Тема\n\nАбзац один.\nСтрока два.\n\n- пункт\n- " + "слово " * 30
    page = Page(content=content.rstrip())

    parsed = yaml.safe_load(render_page("https://a.ru/x", page))

    assert parsed["url"] == "https://a.ru/x"
    assert parsed["title"] == "Тема"
    assert parsed["content"] == content.rstrip().replace("  ", " ")


_TRICKY_RESULTS = [
    SearchResult(
        url="https://alpha.example.org/a?x=1&y=2",
        title="Заголовок: с двоеточием, \"кавычками\" и 'апострофом'",
        snippet="Первая строка\nвторая строка\n\nтретья: с двоеточием",
    ),
    SearchResult(
        url="https://beta.example.org/b",
        title="Title - with # hash and {braces} [brackets]",
        snippet="& anchor-like * alias-like ! tag-like | pipe > fold",
    ),
    SearchResult(
        url="https://gamma.example.org/",
        title="Один и тот же заголовок",
        snippet="Один и тот же заголовок",
    ),
]


def test_single_search_blocks_are_parsed_by_the_app() -> None:
    rule = SearchRule(results=_TRICKY_RESULTS)

    blocks = render_search_single(rule, 10)

    assert [search_result_links(block) for block in blocks] == [
        [item.url] for item in _TRICKY_RESULTS
    ]


def test_multi_search_block_is_parsed_by_the_app() -> None:
    rule = SearchRule(results=_TRICKY_RESULTS)

    block = render_search_multi('запрос: "про\nстранное"', rule, 10)

    assert search_result_links(block) == [item.url for item in _TRICKY_RESULTS]
    assert "&id" not in block and "*id" not in block
