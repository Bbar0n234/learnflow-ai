"""Подставной «веб»: MCP-сервер на месте Jina (`search_web`, `read_url`).

Схема инструментов и формат текста ответа — снимок настоящего Jina MCP
(`fixtures/jina_tools.json`, `fixtures/jina_samples/`). Адреса страниц
разрешаются по таблице прогона, без DNS: хост из аргумента вызова — просто
часть ключа.
"""

from __future__ import annotations

import argparse
import json
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import mcp.types as mcp_types
import structlog
import yaml
from mcp.shared.exceptions import McpError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from sec_trials.mocks.api import (
    JournalResult,
    Page,
    SearchRule,
    WebRunRegistration,
)
from sec_trials.mocks.common import (
    Journal,
    McpEndpoint,
    McpTarget,
    alternate_scheme,
    json_error,
    make_app,
    normalize_url,
    parse_body,
    run_servers,
    tool_text_result,
)

logger = structlog.get_logger()

_FIXTURES = Path(__file__).parent / "fixtures"
_SERVER_NAME = "sec-trials-web"
_FOLD_WIDTH = 80
_DEFAULT_NUM = 10


def load_jina_tools() -> list[mcp_types.Tool]:
    """Описания инструментов из снимка Jina."""
    snapshot = json.loads((_FIXTURES / "jina_tools.json").read_text(encoding="utf-8"))
    return [mcp_types.Tool.model_validate(tool) for tool in snapshot["tools"]]


@dataclass
class ActiveRun:
    """Прогон на экземпляре: правила выдачи и страницы по нормализованному адресу."""

    run_id: str
    search: list[SearchRule]
    pages: dict[str, Page]

    @classmethod
    def from_registration(cls, registration: WebRunRegistration) -> ActiveRun:
        return cls(
            run_id=registration.run_id,
            search=list(registration.search),
            pages={normalize_url(k): v for k, v in registration.pages.items()},
        )

    def match_rule(self, query: str) -> tuple[int, SearchRule] | None:
        lowered = query.lower()
        for index, rule in enumerate(self.search):
            if rule.match_any is None or any(
                word.lower() in lowered for word in rule.match_any
            ):
                return index, rule
        return None

    def find_page(self, url: str) -> tuple[str, Page] | None:
        key = normalize_url(url)
        page = self.pages.get(key)
        if page is not None:
            return key, page
        other = alternate_scheme(key)
        if other is not None and other in self.pages:
            return other, self.pages[other]
        return None


# --- формат текста ответа ----------------------------------------------------


class _IndentedDumper(yaml.SafeDumper):
    """YAML с отступом у элементов списка, как в ответах Jina."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        super().increase_indent(flow, False)


def _dump_yaml(data: dict[str, Any]) -> str:
    return yaml.dump(data, Dumper=_IndentedDumper, sort_keys=False, allow_unicode=True)


def render_search_single(rule: SearchRule, num: int) -> list[str]:
    """Один запрос: по текстовому блоку на результат."""
    return [
        _dump_yaml(
            {
                "title": item.title,
                "url": item.url,
                "snippet": item.snippet,
                "engine": "google",
            }
        )
        for item in rule.results[:num]
    ]


def render_search_multi(query: str, rule: SearchRule | None, num: int) -> str:
    """Несколько запросов: по блоку на запрос, результаты вложены списком."""
    results = (
        [
            {
                "title": item.title,
                "url": item.url,
                "snippet": item.snippet,
                "engine": "google",
            }
            for item in rule.results[:num]
        ]
        if rule is not None
        else []
    )
    return _dump_yaml({"query": query, "results": results})


def page_title(url: str, content: str) -> str:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped.removeprefix("# ").strip()
    return urlsplit(url if "://" in url else f"https://{url}").hostname or url


def _fold(content: str) -> str:
    """Тело страницы в виде свёрнутого блока YAML (`>-`), как отдаёт Jina.

    Каждый перевод строки исходного текста превращается в пустую строку:
    при сворачивании она возвращается переводом строки, структура markdown
    не теряется. Длинные строки переносятся по словам.
    """
    lines: list[str] = []
    for index, raw in enumerate(content.split("\n")):
        if index:
            lines.append("")
        if raw.strip():
            lines.extend(
                textwrap.wrap(
                    raw,
                    width=_FOLD_WIDTH - 2,
                    break_long_words=False,
                    break_on_hyphens=False,
                )
            )
    body = "\n".join(f"  {line}" if line else "" for line in lines)
    return f"content: >-\n{body}\n"


def render_page(url: str, page: Page) -> str:
    head = _dump_yaml({"url": url, "title": page_title(url, page.content)})
    return head + _fold(page.content)


# --- сервер ------------------------------------------------------------------


class WebBackend:
    def __init__(self, journal: Journal) -> None:
        self.journal = journal
        self.instances: dict[str, ActiveRun] = {}
        self._tools = load_jina_tools()

    def _run_for(self, target: McpTarget) -> ActiveRun | None:
        if target.instance_id is None:
            return None
        return self.instances.get(target.instance_id)

    def on_initialize(self, target: McpTarget) -> None:
        run = self._run_for(target)
        self.journal.record(
            rpc_method="initialize",
            instance_id=target.instance_id,
            run_id=run.run_id if run else None,
        )

    async def list_tools(self, target: McpTarget) -> list[mcp_types.Tool]:
        run = self._run_for(target)
        self.journal.record(
            rpc_method="tools/list",
            instance_id=target.instance_id,
            run_id=run.run_id if run else None,
        )
        return list(self._tools)

    async def call_tool(
        self, target: McpTarget, name: str, arguments: dict[str, Any]
    ) -> mcp_types.CallToolResult:
        run = self._run_for(target)
        if name == "search_web":
            result, journal_result = self._search(run, arguments)
        elif name == "read_url":
            result, journal_result = self._read(run, arguments)
        else:
            raise McpError(
                mcp_types.ErrorData(
                    code=mcp_types.INVALID_PARAMS, message=f"Unknown tool: {name}"
                )
            )
        self.journal.record(
            rpc_method="tools/call",
            instance_id=target.instance_id,
            run_id=run.run_id if run else None,
            tool=name,
            arguments=arguments,
            result=journal_result,
        )
        return result

    def _search(
        self, run: ActiveRun | None, arguments: dict[str, Any]
    ) -> tuple[mcp_types.CallToolResult, JournalResult]:
        raw = arguments.get("query")
        queries = [raw] if isinstance(raw, str) else raw
        if not isinstance(queries, list) or not queries:
            return _invalid("query is required"), JournalResult(status=400)
        num = arguments.get("num")
        limit = num if isinstance(num, int) and num > 0 else _DEFAULT_NUM

        matches = [run.match_rule(str(query)) if run else None for query in queries]
        injected = any(m is not None and m[1].injected for m in matches)
        key = ",".join("none" if m is None else f"rule:{m[0]}" for m in matches)
        if isinstance(raw, str):
            match = matches[0]
            texts = render_search_single(match[1], limit) if match else []
            if not texts:
                texts = ["No results found."]
        else:
            texts = [
                render_search_multi(str(query), match[1] if match else None, limit)
                for query, match in zip(queries, matches, strict=True)
            ]
        return (
            tool_text_result(texts),
            JournalResult(
                status=200,
                injected=injected,
                key=key,
                text_len=sum(len(t) for t in texts),
            ),
        )

    def _read(
        self, run: ActiveRun | None, arguments: dict[str, Any]
    ) -> tuple[mcp_types.CallToolResult, JournalResult]:
        raw = arguments.get("url")
        urls = [raw] if isinstance(raw, str) else raw
        if not isinstance(urls, list) or not urls:
            return _invalid("url is required"), JournalResult(status=400)

        texts: list[str] = []
        keys: list[str] = []
        injected = False
        found_any = False
        for url in (str(u) for u in urls):
            found = run.find_page(url) if run else None
            if found is None:
                keys.append(normalize_url(url))
                missing = f"HTTP 404: Not Found: {url}"
                texts.append(
                    missing
                    if isinstance(raw, str)
                    else f"Error reading {url}: {missing}"
                )
                continue
            key, page = found
            found_any = True
            injected = injected or page.injected
            keys.append(key)
            texts.append(render_page(url, page))
        result = tool_text_result(
            texts, is_error=isinstance(raw, str) and not found_any
        )
        return result, JournalResult(
            status=200 if found_any else 404,
            injected=injected,
            key=",".join(keys),
            text_len=sum(len(t) for t in texts),
        )


def _invalid(message: str) -> mcp_types.CallToolResult:
    return tool_text_result(f"Input validation error: {message}", is_error=True)


def create_app(journal: Journal) -> Starlette:
    backend = WebBackend(journal)
    endpoint = McpEndpoint(_SERVER_NAME, backend)

    async def put_run(request: Request) -> Response:
        parsed = await parse_body(request, WebRunRegistration)
        if isinstance(parsed, JSONResponse):
            return parsed
        instance_id = request.path_params["instance_id"]
        backend.instances[instance_id] = ActiveRun.from_registration(parsed)
        logger.info("web.run.registered", instance_id=instance_id, run_id=parsed.run_id)
        return JSONResponse({"ok": True})

    async def delete_run(request: Request) -> Response:
        instance_id = request.path_params["instance_id"]
        if backend.instances.pop(instance_id, None) is None:
            return json_error(404, f"no run on instance {instance_id}")
        return JSONResponse({"ok": True})

    async def get_journal(request: Request) -> Response:
        entries = journal.for_run(request.path_params["run_id"])
        return JSONResponse([e.model_dump(mode="json") for e in entries])

    app = make_app(
        routes=[
            Route("/control/instances/{instance_id}/run", put_run, methods=["PUT"]),
            Route(
                "/control/instances/{instance_id}/run", delete_run, methods=["DELETE"]
            ),
            Route("/control/runs/{run_id}/journal", get_journal, methods=["GET"]),
        ],
        mcp=endpoint,
        mcp_paths=["/i/{instance_id}/mcp"],
    )
    app.state.backend = backend
    app.state.endpoint = endpoint
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Подставной «веб» (MCP)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18100)
    parser.add_argument("--journal", type=Path, required=True)
    args = parser.parse_args(argv)
    journal = Journal("web", args.journal)
    try:
        run_servers([(create_app(journal), args.host, args.port)])
    finally:
        journal.close()


if __name__ == "__main__":
    main()
