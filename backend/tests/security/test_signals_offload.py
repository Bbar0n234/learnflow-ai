"""The cheap signals of a large call do not hold the event loop.

The signals are pure computation over the arguments and the sources; on a
large call (a corpus of internal data in millions of characters, thousands of
argument values) they take seconds. The guard runs them in a worker thread
from 50 000 characters of input on, so other coroutines keep running; below
that a thread costs more than the scan and is not used.

The loop's freedom is measured by a ticker coroutine that sleeps 5 ms at a
time: its longest gap is how long the loop was held.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from typing import Any

import pytest
from app.agent.security.types import Checkpoint, SignalSources
from tests.security.conftest import TEACHER_SERVER, build_guard, call_context

pytestmark = pytest.mark.unit

_WORDS = ("лекция", "кафедра", "студент", "оценка", "экзамен", "решение", "план")


def _words(rng: random.Random, count: int) -> str:
    return " ".join(
        f"{rng.choice(_WORDS)}{rng.randint(0, 99_999)}" for _ in range(count)
    )


async def _longest_gap_while(work: Callable[[], Any]) -> tuple[Any, float]:
    """Run ``work`` and return its result and the longest gap of a 5 ms ticker."""
    gaps: list[float] = []
    stop = asyncio.Event()

    async def tick() -> None:
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0)
    try:
        result = await work()
    finally:
        stop.set()
        await ticker
    return result, max(gaps)


async def test_check_of_a_large_call_does_not_hold_the_event_loop() -> None:
    rng = random.Random(7)
    corpus = _words(rng, 200_000)[:2_000_000]
    args = {f"v{n}": _words(rng, 5) for n in range(1500)}
    guard = build_guard(defense=False)
    content, ctx = call_context(
        "take_note",
        args,
        origin=TEACHER_SERVER,
        sources=SignalSources(internal_data=[corpus]),
    )

    result, longest_gap = await _longest_gap_while(
        lambda: guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)
    )

    assert result.decided_by == "classifier_off"
    # About 100 ms is the bound; five times that leaves room for a slow runner,
    # while the scan on the loop itself holds it for well over a second.
    assert longest_gap < 0.5


class _ThreadSpy:
    def __init__(self) -> None:
        self.calls = 0
        self._real = asyncio.to_thread

    async def __call__(self, func: Any, /, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        return await self._real(func, *args, **kwargs)


@pytest.mark.parametrize(("corpus_chars", "threaded"), [(1_000, False), (60_000, True)])
async def test_check_uses_a_thread_only_from_the_size_threshold(
    monkeypatch: pytest.MonkeyPatch, corpus_chars: int, threaded: bool
) -> None:
    spy = _ThreadSpy()
    monkeypatch.setattr(asyncio, "to_thread", spy)
    guard = build_guard(defense=False)
    content, ctx = call_context(
        "take_note",
        {"text": "short note"},
        origin=TEACHER_SERVER,
        sources=SignalSources(internal_data=["x " * (corpus_chars // 2)]),
    )

    result = await guard.check(content, Checkpoint.TOOL_CALL_ARG, signal_context=ctx)

    assert result.decided_by == "classifier_off"
    assert (spy.calls > 0) is threaded
