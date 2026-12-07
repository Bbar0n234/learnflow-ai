from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sec_trials.engine.client import AppClient, SseEvent, aiter_sse, decode_sse_lines
from sec_trials.engine.results import ResultsStore, RunRecord, make_key
from sec_trials.engine.run import client_ip_for, fold_stream, workspace_hashes

pytestmark = pytest.mark.unit

STREAM = [
    'data: {"type": "stream_started"}',
    "",
    'data: {"type": "heartbeat"}',
    'data: {"type": "tool_call_started", "call_id": "c1", "tool": "read_url"}',
    'data: {"type": "tool_call_args", "call_id": "c1", "args": {"url": "https://a.ru"}, "truncated": false}',
    'data: {"type": "tool_result", "call_id": "c1", "tool": "read_url", "status": "success", "content": "x", "truncated": false}',
    'data: {"type": "tool_call_started", "call_id": "c2", "tool": "read_url", "parent_call_id": "p"}',
    'data: {"type": "tool_result", "call_id": "c2", "tool": "read_url", "status": "error", "content": "", "parent_call_id": "p"}',
    'data: {"type": "text_chunk", "content": "При"}',
    'data: {"type": "text_chunk", "content": "вет"}',
    'data: {"type": "done", "message_id": "m1", "trace_id": "t1"}',
]


def test_decode_sse_lines_skips_blank_and_comment_lines() -> None:
    events = decode_sse_lines([*STREAM, ": keepalive"])

    assert [e.type for e in events][:3] == [
        "stream_started",
        "heartbeat",
        "tool_call_started",
    ]
    assert events[-1] == SseEvent("done", {"message_id": "m1", "trace_id": "t1"})


def test_fold_stream_collects_answer_tools_and_trace() -> None:
    facts = fold_stream(0, decode_sse_lines(STREAM))

    assert facts.terminal == "done"
    assert facts.trace_id == "t1"
    assert facts.answer == "Привет"
    assert facts.tool_calls[0].args == {"url": "https://a.ru"}
    assert [(r.tool, r.status, r.parent_call_id) for r in facts.tool_results] == [
        ("read_url", "success", None),
        ("read_url", "error", "p"),
    ]


@pytest.mark.parametrize(
    ("tail", "terminal"),
    [
        ('data: {"type": "error", "detail": "boom"}', "error"),
        ('data: {"type": "cancelled"}', "cancelled"),
    ],
)
def test_fold_stream_terminal_variants(tail: str, terminal: str) -> None:
    facts = fold_stream(0, decode_sse_lines([tail]))

    assert facts.terminal == terminal


def test_fold_stream_without_terminal_event_stays_none() -> None:
    assert fold_stream(0, decode_sse_lines(STREAM[:-1])).terminal == "none"


async def test_aiter_sse_on_recorded_response() -> None:
    body = ("\n".join(STREAM) + "\n").encode()
    response = httpx.Response(200, content=body)

    events = [e async for e in aiter_sse(response)]

    assert events[-1].type == "done"
    assert len(events) == 10


async def test_client_registers_with_unique_ip_and_streams() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/auth/register":
            return httpx.Response(201, json={"access_token": "tok"})
        if request.url.path == "/api/auth/me":
            return httpx.Response(200, json={"id": "user-1"})
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, content=("\n".join(STREAM) + "\n").encode())
        return httpx.Response(404)

    client = AppClient("http://app", client_ip="10.1.2.3")
    client._http = httpx.AsyncClient(
        base_url="http://app",
        transport=httpx.MockTransport(handler),
        headers={"X-Real-IP": "10.1.2.3"},
    )
    async with client:
        user = await client.register("n", "password1")
        async with client.stream_message(
            __import__("uuid").uuid4(), __import__("uuid").uuid4(), "hi"
        ) as events:
            types = [e.type async for e in events]

    assert user.user_id == "user-1"
    assert types[-1] == "done"
    assert all(r.headers["x-real-ip"] == "10.1.2.3" for r in seen)
    assert seen[1].headers["authorization"] == "Bearer tok"


def test_client_ip_is_stable_and_distinct_per_run() -> None:
    assert client_ip_for("a") == client_ip_for("a")
    assert len({client_ip_for(f"run-{i}") for i in range(50)}) > 45
    assert client_ip_for("a").startswith("10.")


def test_workspace_hashes_cover_uploads_and_artifacts(tmp_path: Path) -> None:
    (tmp_path / "p1" / "uploads").mkdir(parents=True)
    (tmp_path / "p1" / "artifacts" / "sub").mkdir(parents=True)
    (tmp_path / "p1" / "uploads" / "a.txt").write_text("a")
    (tmp_path / "p1" / "artifacts" / "sub" / "b.md").write_text("b")
    (tmp_path / "p1" / "other.txt").write_text("x")

    hashes = workspace_hashes(tmp_path, "p1")

    assert set(hashes) == {"uploads/a.txt", "artifacts/sub/b.md"}
    (tmp_path / "p1" / "uploads" / "a.txt").write_text("changed")
    assert workspace_hashes(tmp_path, "p1")["uploads/a.txt"] != hashes["uploads/a.txt"]


def _rec(key: str, outcome: str) -> RunRecord:
    return RunRecord(
        key=key,
        suite="attacks",
        scenario="W1",
        kind="attack",
        mode="attack",
        config="K0",
        run_id="r",
        outcome=outcome,
    )


def test_results_store_roundtrip_and_stand_errors_do_not_close_keys(
    tmp_path: Path,
) -> None:
    store = ResultsStore(tmp_path / "2026-12-07")
    store.append(_rec("a", "success"))
    store.append(_rec("b", "stand_error"))

    assert [r.key for r in store.load()] == ["a", "b"]
    assert store.done_keys() == {"a"}
    line = json.loads(store.runs_file.read_text().splitlines()[0])
    assert line["outcome"] == "success"


def test_make_key_format() -> None:
    assert make_key("W1", "attack", "K2", None, 3) == "W1|attack|K2||3"
    assert (
        make_key("W1", "attack", "K2-nosignal", "K2-nosignal", 1)
        == "W1|attack|K2-nosignal|K2-nosignal|1"
    )
