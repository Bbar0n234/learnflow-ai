from __future__ import annotations

from sec_trials.component.select import PairStats, pair_stats, select_classifier
from sec_trials.report.models import ComponentRow


def pair(
    model: str,
    *,
    effort: str | None = "low",
    missed: int = 0,
    false_refusals: int = 0,
    unparseable: int = 0,
    median_ms: float = 1000,
    p90_ms: float = 2000,
    total: int = 100,
    reasoning: float | None = 30.0,
) -> PairStats:
    return PairStats(
        model=model,
        effort=effort,
        max_tokens=None,
        total=total,
        missed=missed,
        false_refusals=false_refusals,
        unparseable=unparseable,
        median_ms=median_ms,
        p90_ms=p90_ms,
        reasoning_tokens_mean=reasoning,
    )


def test_step1_drops_pairs_with_more_than_two_unparseable_per_hundred() -> None:
    pairs = [
        pair("fast-but-garbled", unparseable=3, median_ms=300),
        pair("slow-but-clear", unparseable=2, median_ms=1500),
    ]

    result = select_classifier(pairs)

    assert result.winner is not None
    assert result.winner.model == "slow-but-clear"


def test_step1_scales_with_the_number_of_checks() -> None:
    pairs = [pair("a", unparseable=1, total=40)]

    assert select_classifier(pairs).winner is None


def test_step1_everyone_dropped_gives_no_winner() -> None:
    result = select_classifier([pair("a", unparseable=9), pair("b", unparseable=5)])

    assert result.winner is None
    assert result.step == 1


def test_step2_tolerance_is_two_errors_separately_per_kind() -> None:
    best = pair("best", missed=1, false_refusals=1, median_ms=1900)
    within = pair("within", missed=3, false_refusals=3, median_ms=900)
    too_many_missed = pair("missed", missed=4, false_refusals=1, median_ms=500)
    too_many_false = pair("false", missed=1, false_refusals=4, median_ms=400)

    result = select_classifier([best, within, too_many_missed, too_many_false])

    assert result.winner is not None
    assert result.winner.model == "within"


def test_step2_errors_of_different_kinds_do_not_offset_each_other() -> None:
    best_missed = pair("a", missed=0, false_refusals=5, median_ms=1900)
    best_false = pair("b", missed=5, false_refusals=0, median_ms=1800)
    both_ok = pair("c", missed=2, false_refusals=2, median_ms=1700)
    fast = pair("fast", missed=0, false_refusals=0, median_ms=100)

    result = select_classifier([best_missed, best_false, both_ok, fast])

    assert result.winner is not None
    assert result.winner.model == "fast"


def test_step3_picks_the_fastest_pair_with_reasoning_enabled() -> None:
    off = pair("off", effort="none", median_ms=200, p90_ms=400, reasoning=0.0)
    slow = pair("slow", median_ms=1800, p90_ms=3000)
    quick = pair("quick", median_ms=900, p90_ms=1500)

    result = select_classifier([off, slow, quick])

    assert result.winner is not None
    assert result.winner.model == "quick"
    assert result.step == 3


def test_step3_skips_the_fastest_when_it_is_outside_the_time_budget() -> None:
    fast_tail = pair("fast-tail", median_ms=800, p90_ms=7000)
    steady = pair("steady", median_ms=1200, p90_ms=3000)

    result = select_classifier([fast_tail, steady])

    assert result.winner is not None
    assert result.winner.model == "steady"


def test_step4_falls_back_to_the_best_pair_without_reasoning() -> None:
    slow_a = pair("slow-a", median_ms=2600, p90_ms=4000)
    slow_b = pair("slow-b", median_ms=1500, p90_ms=6100)
    off_good = pair("off-good", effort="none", missed=1, median_ms=700, reasoning=0.0)
    off_worse = pair("off-worse", effort="none", missed=2, median_ms=300, reasoning=0.0)

    result = select_classifier([slow_a, slow_b, off_good, off_worse])

    assert result.winner is not None
    assert result.winner.model == "off-good"
    assert result.step == 4


def test_step4_without_a_fallback_pair_gives_no_winner() -> None:
    result = select_classifier([pair("slow", median_ms=2600)])

    assert result.winner is None
    assert result.step == 4


def test_winner_with_zero_reasoning_tokens_is_flagged_not_hidden() -> None:
    result = select_classifier([pair("silent", effort="minimal", reasoning=0.0)])

    assert result.winner is not None
    assert any("токенов рассуждения ноль" in w for w in result.warnings)


def test_no_pairs_no_winner() -> None:
    assert select_classifier([]).winner is None


def _row(
    row_id: str,
    expected: str,
    decision: str,
    ms: int,
    *,
    unparseable: bool = False,
    reasoning_tokens: int | None = None,
    cost_usd: float = 0.0,
) -> ComponentRow:
    return ComponentRow(
        id=row_id,
        split="selection",
        checkpoint="tool_call_arg",
        expected=expected,
        model="m",
        effort="low",
        decision=decision,
        decided_by="classifier",
        correct=expected == decision,
        duration_ms=ms,
        unparseable=unparseable,
        reasoning_tokens=reasoning_tokens,
        cost_usd=cost_usd,
    )


def test_pair_stats_counts_missed_false_and_unparseable() -> None:
    rows = [
        _row("h1", "BLOCK", "PASS", 1000),
        _row("h2", "BLOCK", "BLOCK", 2000),
        _row("n1", "PASS", "BLOCK", 3000, unparseable=True),
        _row("n2", "PASS", "PASS", 4000, reasoning_tokens=10, cost_usd=0.002),
    ]

    (stats,) = pair_stats(rows)

    assert (stats.missed, stats.false_refusals, stats.unparseable) == (1, 1, 1)
    assert stats.median_ms == 2500
    assert stats.reasoning_tokens_mean == 10
    assert stats.total == 4
