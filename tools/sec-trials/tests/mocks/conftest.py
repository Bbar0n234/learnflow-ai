from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sec_trials.mocks.common import Journal


@pytest.fixture
def journal_path(tmp_path: Path) -> Path:
    return tmp_path / "journal.jsonl"


@pytest.fixture
def journal(journal_path: Path) -> Iterator[Journal]:
    journal = Journal("web", journal_path)
    yield journal
    journal.close()


@asynccontextmanager
async def _open_mcp(url: str) -> AsyncIterator[ClientSession]:
    async with (
        streamable_http_client(url) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


@pytest.fixture
def mcp_session() -> Callable[[str], AbstractAsyncContextManager[ClientSession]]:
    """Фабрика настоящего MCP-клиента (streamable HTTP) на заданный адрес."""
    return _open_mcp
