from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from sec_trials.engine import budget
from sec_trials.facts.applog import UsageEvent

pytestmark = pytest.mark.unit

PRICING = budget.PricingTable(
    [
        (
            re.compile("^m/x"),
            budget.ModelPrice(
                input=1e-6, output=2e-6, output_reasoning=3e-6, input_cache_read=1e-7
            ),
        )
    ]
)


def _usage(**kw: object) -> UsageEvent:
    base: dict[str, object] = {
        "user_id": "u1",
        "role": "agent",
        "model": "m/x",
        "input_tokens": 1000,
        "cached_input_tokens": 400,
        "output_tokens": 500,
        "reasoning_tokens": 100,
    }
    base.update(kw)
    return UsageEvent(**base)  # type: ignore[arg-type]


def test_estimate_splits_cache_and_reasoning() -> None:
    expected = 600 * 1e-6 + 400 * 1e-7 + 400 * 2e-6 + 100 * 3e-6

    assert budget.estimate_event(_usage(), PRICING) == pytest.approx(expected)


def test_estimate_none_without_price_or_tokens() -> None:
    assert budget.estimate_event(_usage(model="other"), PRICING) is None
    assert budget.estimate_event(_usage(input_tokens=None), PRICING) is None
    assert budget.estimate_event(_usage(), None) is None


def test_billed_cost_wins_when_larger_and_estimate_marked() -> None:
    event = _usage(cost_usd=1.0)
    cost = budget.event_cost(event, PRICING)

    assert cost.amount == 1.0
    assert not cost.is_estimate_only
    assert budget.event_cost(_usage(), PRICING).is_estimate_only


def test_cost_of_events_by_role_and_classifier_calls() -> None:
    events = [
        _usage(cost_usd=0.5),
        _usage(role="classifier", cost_usd=0.25),
        _usage(role="classifier", cost_usd=0.25),
    ]

    result = budget.cost_of_events(events, None)

    assert result.total == 1.0
    assert result.by_role == {"agent": 0.5, "classifier": 0.5}
    assert result.classifier_calls == 2
    assert not result.estimated


def test_pricing_table_loads_match_patterns(tmp_path: Path) -> None:
    path = tmp_path / "pricing.yaml"
    path.write_text(
        "models:\n- name: a/b\n  match_pattern: '(?i)^a/b'\n  unit: TOKENS\n  prices: {input: 1.0e-6, output: 2.0e-6}\n"
    )

    table = budget.PricingTable.load(path)

    assert table.price_of("A/B-v2") is not None
    assert table.price_of("c/d") is None


def test_attempts_include_runs_without_results(tmp_path: Path) -> None:
    path = tmp_path / "attempts.jsonl"
    budget.record_attempt("r1", user_id=None, config="K0", path=path)
    budget.record_attempt("r1", user_id="u1", config="K0", path=path)
    budget.record_attempt("r2", user_id=None, config="K2", path=path)
    budget.record_attempt("r3", user_id="u3", config="K2", path=path)

    assert budget.load_attempts(path) == {"K0": {"u1"}, "K2": {"u3"}}


def test_spend_tracker_sums_all_attempt_users_incrementally(tmp_path: Path) -> None:
    log = tmp_path / "i.log"
    lines = [
        {
            "event": "llm.usage",
            "user_id": "u1",
            "role": "agent",
            "model": "m/x",
            "cost_usd": 0.1,
        },
        {
            "event": "llm.usage",
            "user_id": "stranger",
            "role": "agent",
            "model": "m/x",
            "cost_usd": 9.0,
        },
        {
            "event": "llm.usage",
            "user_id": "u2",
            "role": "classifier",
            "model": "m/x",
            "cost_usd": 0.2,
        },
    ]
    log.write_text("".join(json.dumps(x) + "\n" for x in lines))
    tracker = budget.SpendTracker()
    attempts = {"K0": {"u1", "u2"}}

    first = tracker.refresh(attempts, {"i": log})
    with log.open("a") as handle:
        handle.write(json.dumps({**lines[0], "cost_usd": 0.3}) + "\n")
    second = tracker.refresh(attempts, {"i": log})

    assert first == pytest.approx(0.3)
    assert second == pytest.approx(0.6)


def test_snapshot_takes_the_larger_of_log_and_key_delta() -> None:
    assert budget.snapshot(10, 2.0, 5.0, 1.0).spent_usd == 4.0
    assert budget.snapshot(10, 5.0, 5.0, 1.0).spent_usd == 5.0
    assert budget.snapshot(10, 3.0, None, None).spent_usd == 3.0


def test_may_start_counts_in_flight_runs() -> None:
    snap = budget.snapshot(10, 9.0, None, None)

    assert budget.may_start(snap, 0, 0.5)
    assert not budget.may_start(snap, 2, 0.5)
    assert budget.snapshot(10, 10.0, None, None).exhausted is not False


def test_key_usage_reads_data_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "k")
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"data": {"usage": 1.25}})
        )
    )

    assert budget.read_key_usage(client=client) == 1.25
    bad = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    assert budget.read_key_usage(client=bad) is None


def test_budget_limit_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEC_TRIALS_BUDGET_USD", "7.5")
    assert budget.budget_limit(22.0) == 7.5
    monkeypatch.delenv("SEC_TRIALS_BUDGET_USD")
    assert budget.budget_limit(22.0) == 22.0
