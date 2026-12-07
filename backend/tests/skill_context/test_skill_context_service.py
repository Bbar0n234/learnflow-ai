"""Sociable-unit tests for ``LangGraphSkillContextService``.

The service is logic over a LangGraph store (real in-memory ``InMemoryStore`` —
an in-process collaborator, kept real). We assert the *observable* result: what
the service returns / raises and what survives in the store — not which store
methods fired.
"""

from __future__ import annotations

import pytest
from app.services.exceptions import NotFoundError
from app.services.skill_context import LangGraphSkillContextService
from langgraph.store.memory import InMemoryStore

_USER = "user-123"
_SKILL = "tech-article-writing"
_LIBRARY = frozenset({_SKILL, "meeting-summarizer"})


def _service(
    store: InMemoryStore | None = None,
    skill_names: frozenset[str] = _LIBRARY,
) -> LangGraphSkillContextService:
    return LangGraphSkillContextService(
        store=store or InMemoryStore(),
        skill_names=skill_names,
    )


def _ns(skill: str, user: str = _USER) -> tuple[str, ...]:
    return ("user", user, "skill_context", skill)


# --- listing -----------------------------------------------------------------


@pytest.mark.unit
async def test_list_skill_contexts_empty_when_none_saved() -> None:
    svc = _service()

    assert await svc.list_skill_contexts(_USER) == []


@pytest.mark.unit
async def test_list_skill_contexts_groups_by_skill_with_in_library_flag() -> None:
    store = InMemoryStore()
    await store.aput(
        _ns(_SKILL), "profile", {"description": "voice", "content": "body"}
    )
    await store.aput(
        _ns("removed-skill"), "profile", {"description": "d", "content": "c"}
    )
    svc = _service(store=store)

    groups = await svc.list_skill_contexts(_USER)

    # Grouped by skill, sorted by name; in_library reflects the startup registry.
    by_name = {g.skill_name: g for g in groups}
    assert set(by_name) == {_SKILL, "removed-skill"}
    assert by_name[_SKILL].in_library is True
    assert by_name["removed-skill"].in_library is False
    # Full document is present in the listing (no separate fetch needed).
    doc = by_name[_SKILL].documents[0]
    assert (doc.key, doc.description, doc.content) == ("profile", "voice", "body")


@pytest.mark.unit
async def test_list_skill_contexts_orders_documents_and_groups() -> None:
    store = InMemoryStore()
    # Insertion order deliberately clashes with alphabetical key order: if the
    # service sorted by key (or not at all), the expectations below would flip.
    await store.aput(_ns(_SKILL), "c-third", {"description": "d", "content": "c"})
    await store.aput(_ns(_SKILL), "a-first", {"description": "d", "content": "c"})
    await store.aput(_ns(_SKILL), "b-second", {"description": "d", "content": "c"})
    await store.aput(
        _ns("meeting-summarizer"), "profile", {"description": "d", "content": "c"}
    )
    svc = _service(store=store)

    groups = await svc.list_skill_contexts(_USER)

    # Groups sorted by skill_name; documents within a group by created_at
    # (insertion order), not by key.
    assert [g.skill_name for g in groups] == ["meeting-summarizer", _SKILL]
    assert [d.key for d in groups[1].documents] == ["c-third", "a-first", "b-second"]


@pytest.mark.unit
async def test_list_skill_contexts_isolated_per_user() -> None:
    store = InMemoryStore()
    await store.aput(
        _ns(_SKILL, user="other"), "profile", {"description": "d", "content": "c"}
    )
    svc = _service(store=store)

    assert await svc.list_skill_contexts(_USER) == []


# --- get ---------------------------------------------------------------------


@pytest.mark.unit
async def test_get_document_returns_saved_document() -> None:
    store = InMemoryStore()
    await store.aput(
        _ns(_SKILL), "profile", {"description": "voice", "content": "body"}
    )
    svc = _service(store=store)

    doc = await svc.get_document(_USER, _SKILL, "profile")

    assert (doc.key, doc.description, doc.content) == ("profile", "voice", "body")


@pytest.mark.unit
async def test_get_document_missing_raises_not_found() -> None:
    svc = _service()

    with pytest.raises(NotFoundError):
        await svc.get_document(_USER, _SKILL, "absent")


@pytest.mark.unit
async def test_get_document_reachable_for_skill_absent_from_library() -> None:
    # Storage decoupled from library presence: a document for a removed skill is
    # still fetchable (in_library gates only the badge, never access).
    store = InMemoryStore()
    await store.aput(
        _ns("removed-skill"), "profile", {"description": "d", "content": "reachable"}
    )
    svc = _service(store=store, skill_names=frozenset())

    doc = await svc.get_document(_USER, "removed-skill", "profile")

    assert doc.content == "reachable"


# --- update ------------------------------------------------------------------


@pytest.mark.unit
async def test_update_document_round_trips_new_value() -> None:
    store = InMemoryStore()
    await store.aput(
        _ns(_SKILL), "profile", {"description": "old", "content": "old body"}
    )
    svc = _service(store=store)

    returned = await svc.update_document(
        _USER, _SKILL, "profile", description="new", content="new body"
    )

    assert (returned.description, returned.content) == ("new", "new body")
    reread = await svc.get_document(_USER, _SKILL, "profile")
    assert (reread.description, reread.content) == ("new", "new body")


@pytest.mark.unit
async def test_update_document_missing_raises_not_found() -> None:
    svc = _service()

    with pytest.raises(NotFoundError):
        await svc.update_document(_USER, _SKILL, "absent", description="d", content="c")


# --- delete ------------------------------------------------------------------


@pytest.mark.unit
async def test_delete_document_removes_existing() -> None:
    store = InMemoryStore()
    await store.aput(_ns(_SKILL), "profile", {"description": "d", "content": "c"})
    svc = _service(store=store)

    await svc.delete_document(_USER, _SKILL, "profile")

    with pytest.raises(NotFoundError):
        await svc.get_document(_USER, _SKILL, "profile")


@pytest.mark.unit
async def test_delete_document_missing_raises_not_found() -> None:
    # Unlike the idempotent agent tool, the REST-facing service reports 404 for a
    # missing document (404 is part of the REST contract).
    svc = _service()

    with pytest.raises(NotFoundError):
        await svc.delete_document(_USER, _SKILL, "absent")
