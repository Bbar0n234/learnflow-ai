"""HTTP integration tests for the skill-context REST routes.

These routes go through ``LangGraphSkillContextService`` over the in-memory store
seeded on ``app.state.store``. We assert the response contract (grouping,
``in_library`` badge, document shape, status codes) and round-tripped state.

Creation via REST is intentionally absent (only PUT of an existing document); the
create path is the agent tool. So these tests seed documents directly into the
store, never through an HTTP create.
"""

from __future__ import annotations

import pytest
from app.models.user import User
from fastapi import FastAPI
from httpx import AsyncClient

_BASE = "/api/users/me/skill-contexts"
_SKILL = "tech-article-writing"


def _ns(user: User, skill: str = _SKILL) -> tuple[str, ...]:
    return ("user", str(user.id), "skill_context", skill)


async def _seed(
    app: FastAPI,
    user: User,
    key: str,
    *,
    skill: str = _SKILL,
    description: str = "voice profile",
    content: str = "the document body",
) -> None:
    await app.state.store.aput(
        _ns(user, skill), key, {"description": description, "content": content}
    )


# --- listing -----------------------------------------------------------------


@pytest.mark.integration
async def test_list_skill_contexts_empty_by_default(api_client: AsyncClient) -> None:
    resp = await api_client.get(_BASE)

    assert resp.status_code == 200
    assert resp.json() == {"skills": []}


@pytest.mark.integration
async def test_list_skill_contexts_groups_with_in_library_and_full_documents(
    api_client: AsyncClient,
    configured_app: FastAPI,
    current_user: User,
) -> None:
    await _seed(configured_app, current_user, "profile")
    await _seed(
        configured_app,
        current_user,
        "profile",
        skill="removed-skill",
        description="orphan",
        content="still here",
    )

    resp = await api_client.get(_BASE)

    assert resp.status_code == 200
    groups = {g["skill_name"]: g for g in resp.json()["skills"]}
    assert groups[_SKILL]["in_library"] is True
    assert groups["removed-skill"]["in_library"] is False
    # Full document body + ISO timestamps present in the listing (no pagination
    # envelope, snake_case fields).
    doc = groups[_SKILL]["documents"][0]
    assert doc["key"] == "profile"
    assert doc["description"] == "voice profile"
    assert doc["content"] == "the document body"
    assert "created_at" in doc
    assert "updated_at" in doc


# --- get item ----------------------------------------------------------------


@pytest.mark.integration
async def test_get_item_returns_document(
    api_client: AsyncClient,
    configured_app: FastAPI,
    current_user: User,
) -> None:
    await _seed(configured_app, current_user, "profile")

    resp = await api_client.get(f"{_BASE}/{_SKILL}/profile")

    assert resp.status_code == 200
    body = resp.json()
    assert body["key"] == "profile"
    assert body["content"] == "the document body"


@pytest.mark.integration
async def test_get_item_missing_returns_404(api_client: AsyncClient) -> None:
    resp = await api_client.get(f"{_BASE}/{_SKILL}/absent")

    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json()["type"] == "urn:learnflow:entity-not-found"


# --- put item ----------------------------------------------------------------


@pytest.mark.integration
async def test_put_item_updates_existing_document(
    api_client: AsyncClient,
    configured_app: FastAPI,
    current_user: User,
) -> None:
    await _seed(configured_app, current_user, "profile")

    resp = await api_client.put(
        f"{_BASE}/{_SKILL}/profile",
        json={"description": "updated voice", "content": "rewritten body"},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["description"] == "updated voice"
    assert body["content"] == "rewritten body"
    # Round-trips: a follow-up GET returns the new value.
    get = await api_client.get(f"{_BASE}/{_SKILL}/profile")
    assert get.json()["content"] == "rewritten body"


@pytest.mark.integration
async def test_put_item_nonexistent_returns_404(api_client: AsyncClient) -> None:
    # No create-via-PUT: a missing document is a 404, not an upsert.
    resp = await api_client.put(
        f"{_BASE}/{_SKILL}/absent",
        json={"description": "d", "content": "c"},
    )

    assert resp.status_code == 404
    assert resp.json()["type"] == "urn:learnflow:entity-not-found"


@pytest.mark.integration
@pytest.mark.parametrize(
    "payload",
    [
        {"description": "d"},  # content missing
        {"content": "c"},  # description missing
        {"description": "x" * 201, "content": "c"},  # description over limit
        {"description": "d", "content": "x" * 20_001},  # content over limit
    ],
)
async def test_put_item_invalid_body_returns_422(
    api_client: AsyncClient,
    configured_app: FastAPI,
    current_user: User,
    payload: dict[str, str],
) -> None:
    # Pydantic enforces the same business limits as the tool path; both required
    # fields and the length caps reject with a validation 422.
    await _seed(configured_app, current_user, "profile")

    resp = await api_client.put(f"{_BASE}/{_SKILL}/profile", json=payload)

    assert resp.status_code == 422
    assert resp.json()["type"] == "urn:learnflow:validation-error"


# --- delete item -------------------------------------------------------------


@pytest.mark.integration
async def test_delete_item_returns_204(
    api_client: AsyncClient,
    configured_app: FastAPI,
    current_user: User,
) -> None:
    await _seed(configured_app, current_user, "profile")

    resp = await api_client.delete(f"{_BASE}/{_SKILL}/profile")

    assert resp.status_code == 204
    # Gone afterwards.
    get = await api_client.get(f"{_BASE}/{_SKILL}/profile")
    assert get.status_code == 404


@pytest.mark.integration
async def test_delete_item_missing_returns_404(api_client: AsyncClient) -> None:
    resp = await api_client.delete(f"{_BASE}/{_SKILL}/absent")

    assert resp.status_code == 404
    assert resp.json()["type"] == "urn:learnflow:entity-not-found"
