"""HTTP integration tests for the user-memory / custom-instructions routes.

These routes go through ``LangGraphUserMemoryService`` over the in-memory store
seeded on ``app.state.store``. We assert the response contract and round-tripped
state.
"""

from __future__ import annotations

import pytest
from app.models.user import User
from fastapi import FastAPI
from httpx import AsyncClient


@pytest.mark.integration
async def test_get_instructions_empty_by_default(api_client: AsyncClient) -> None:
    resp = await api_client.get("/api/users/me/instructions")

    assert resp.status_code == 200
    assert resp.json()["content"] == ""


@pytest.mark.integration
async def test_put_then_get_instructions_round_trips(
    api_client: AsyncClient,
) -> None:
    put = await api_client.put(
        "/api/users/me/instructions", json={"content": "Answer in bullet points"}
    )
    get = await api_client.get("/api/users/me/instructions")

    assert put.status_code == 200
    assert put.json()["content"] == "Answer in bullet points"
    assert get.json()["content"] == "Answer in bullet points"


@pytest.mark.integration
async def test_list_memories_empty_by_default(api_client: AsyncClient) -> None:
    resp = await api_client.get("/api/users/me/memories")

    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 0
    assert body["items"] == []


@pytest.mark.integration
async def test_list_memories_returns_seeded_items(
    api_client: AsyncClient,
    configured_app: FastAPI,
    current_user: User,
) -> None:
    store = configured_app.state.store
    await store.aput(
        ("user", str(current_user.id), "memory"),
        "prefers-bullets",
        {"description": "formatting", "content": "use bullets"},
    )

    resp = await api_client.get("/api/users/me/memories")

    body = resp.json()
    assert body["total"] == 1
    assert body["items"][0]["key"] == "prefers-bullets"
    assert body["items"][0]["content"] == "use bullets"


@pytest.mark.integration
async def test_delete_memory_returns_204(
    api_client: AsyncClient,
    configured_app: FastAPI,
    current_user: User,
) -> None:
    store = configured_app.state.store
    await store.aput(("user", str(current_user.id), "memory"), "k", {"content": "c"})

    resp = await api_client.delete("/api/users/me/memories/k")

    assert resp.status_code == 204
    remaining = await api_client.get("/api/users/me/memories")
    assert remaining.json()["total"] == 0
