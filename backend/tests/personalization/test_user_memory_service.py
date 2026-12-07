"""Sociable-unit tests for ``LangGraphUserMemoryService``.

The service is logic over a LangGraph store (real in-memory ``InMemoryStore`` —
an in-process collaborator, not a painful boundary, so we keep it real) We assert the *observable* result: what comes back out
of the store and what the service returns / raises, not which store methods
fired.
"""

from __future__ import annotations

import pytest
from app.services.user_memory import LangGraphUserMemoryService
from langgraph.store.memory import InMemoryStore

_USER = "user-123"


def _service() -> LangGraphUserMemoryService:
    return LangGraphUserMemoryService(store=InMemoryStore())


@pytest.mark.unit
async def test_get_instructions_returns_empty_when_absent() -> None:
    svc = _service()

    assert await svc.get_instructions(_USER) == ""


@pytest.mark.unit
async def test_update_then_get_instructions_round_trips_content() -> None:
    svc = _service()

    returned = await svc.update_instructions(_USER, "Always answer in bullets")

    assert returned == "Always answer in bullets"
    assert await svc.get_instructions(_USER) == "Always answer in bullets"


@pytest.mark.unit
async def test_update_instructions_isolated_per_user() -> None:
    svc = _service()

    await svc.update_instructions(_USER, "mine")

    assert await svc.get_instructions("other-user") == ""


@pytest.mark.unit
async def test_list_memories_returns_empty_when_none_saved() -> None:
    svc = _service()

    assert await svc.list_memories(_USER) == []


@pytest.mark.unit
async def test_list_memories_returns_saved_items() -> None:
    store = InMemoryStore()
    svc = LangGraphUserMemoryService(store=store)
    await store.aput(
        ("user", _USER, "memory"),
        "prefers-bullets",
        {"description": "formatting", "content": "use bullets"},
    )

    items = await svc.list_memories(_USER)

    assert [(i.key, i.description, i.content) for i in items] == [
        ("prefers-bullets", "formatting", "use bullets")
    ]


@pytest.mark.unit
async def test_delete_memory_removes_item() -> None:
    store = InMemoryStore()
    svc = LangGraphUserMemoryService(store=store)
    await store.aput(("user", _USER, "memory"), "k", {"content": "c"})

    await svc.delete_memory(_USER, "k")

    assert await svc.list_memories(_USER) == []
