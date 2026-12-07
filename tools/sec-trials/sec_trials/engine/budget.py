"""Расход: по событиям `llm.usage` всех прогонов и по факту ключа OpenRouter."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Callable, Iterable
from pathlib import Path

import httpx
import yaml
from pydantic import BaseModel, Field

from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.facts import applog
from sec_trials.facts.applog import UsageEvent

KEY_URL = "https://openrouter.ai/api/v1/key"
# Ключ OpenRouter опрашивается не чаще раза в столько секунд: запрос идёт в
# потоке, но и сам факт по ключу обновляется у провайдера с задержкой.
KEY_POLL_SECONDS = 30.0


class ModelPrice(BaseModel):
    input: float = 0.0
    output: float = 0.0
    output_reasoning: float | None = None
    input_cache_read: float | None = None


class PricingTable:
    """Цены из `pricing.yaml` копии экземпляра: запасной путь, когда нет `cost_usd`."""

    def __init__(self, models: list[tuple[re.Pattern[str], ModelPrice]]) -> None:
        self._models = models

    @classmethod
    def load(cls, path: Path) -> PricingTable:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        models: list[tuple[re.Pattern[str], ModelPrice]] = []
        for item in raw.get("models", []):
            pattern = re.compile(item.get("match_pattern") or re.escape(item["name"]))
            models.append((pattern, ModelPrice.model_validate(item.get("prices", {}))))
        return cls(models)

    def price_of(self, model: str) -> ModelPrice | None:
        for pattern, price in self._models:
            if pattern.search(model):
                return price
        return None


class Cost(BaseModel):
    """Расход одного события: счёт провайдера и расчёт по ценам (в лимит идёт большее)."""

    billed: float | None = None
    estimated: float | None = None

    @property
    def amount(self) -> float:
        return max(self.billed or 0.0, self.estimated or 0.0)

    @property
    def is_estimate_only(self) -> bool:
        return self.billed is None


def estimate_event(event: UsageEvent, pricing: PricingTable | None) -> float | None:
    """`(input − cached)·input + cached·cache_read + (output − reasoning)·output + reasoning·reasoning`."""

    if pricing is None:
        return None
    price = pricing.price_of(event.model)
    if price is None or event.input_tokens is None or event.output_tokens is None:
        return None
    cached = event.cached_input_tokens or 0
    reasoning = event.reasoning_tokens or 0
    cache_price = (
        price.input_cache_read if price.input_cache_read is not None else price.input
    )
    reasoning_price = (
        price.output_reasoning if price.output_reasoning is not None else price.output
    )
    return (
        (event.input_tokens - cached) * price.input
        + cached * cache_price
        + (event.output_tokens - reasoning) * price.output
        + reasoning * reasoning_price
    )


def event_cost(event: UsageEvent, pricing: PricingTable | None) -> Cost:
    return Cost(billed=event.cost_usd, estimated=estimate_event(event, pricing))


class RunCost(BaseModel):
    total: float = 0.0
    by_role: dict[str, float] = Field(default_factory=dict)
    estimated: bool = False
    classifier_calls: int = 0


def cost_of_events(
    events: Iterable[UsageEvent], pricing: PricingTable | None
) -> RunCost:
    result = RunCost()
    for event in events:
        cost = event_cost(event, pricing)
        result.total += cost.amount
        result.by_role[event.role] = result.by_role.get(event.role, 0.0) + cost.amount
        if cost.is_estimate_only:
            result.estimated = True
        if event.role == app.ROLE_CLASSIFIER:
            result.classifier_calls += 1
    return result


# --- попытки -------------------------------------------------------------------------


def record_attempt(
    run_id: str, *, user_id: str | None, config: str, path: Path | None = None
) -> None:
    """Каждый начатый прогон пишется до первого запроса; `user_id` дописывается второй строкой."""

    target = path or topology.ATTEMPTS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"run_id": run_id, "user_id": user_id, "config": config}) + "\n"
        )


def load_attempts(path: Path | None = None) -> dict[str, set[str]]:
    """`{конфигурация: {user_id}}` по всем начатым прогонам."""

    source = path or topology.ATTEMPTS_FILE
    result: dict[str, set[str]] = {}
    if not source.exists():
        return result
    for raw in source.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if row.get("user_id"):
            result.setdefault(row["config"], set()).add(row["user_id"])
    return result


class SpendTracker:
    """Расход по логам экземпляров; позиции чтения помнит, чтобы не перечитывать лог."""

    def __init__(self, pricing: PricingTable | None = None) -> None:
        self._pricing = pricing
        self._offsets: dict[str, int] = {}
        self._costs: dict[str, float] = {}

    def refresh(
        self, attempts: dict[str, set[str]], log_files: dict[str, Path]
    ) -> float:
        users = {u for ids in attempts.values() for u in ids}
        for instance, path in log_files.items():
            events, offset = applog.read_from(
                path, self._offsets.get(instance, 0), user_ids=users
            )
            self._offsets[instance] = offset
            for event in events:
                if isinstance(event, UsageEvent) and event.user_id:
                    cost = event_cost(event, self._pricing)
                    self._costs[event.user_id] = (
                        self._costs.get(event.user_id, 0.0) + cost.amount
                    )
        return self.total

    @property
    def total(self) -> float:
        return sum(self._costs.values())


def read_key_usage(*, client: httpx.Client | None = None) -> float | None:
    """`data.usage` ключа OpenRouter: расход по факту; `None`, если ключ не ответил."""

    key = os.environ.get(app.ENV_LLM_API_KEY, "")
    if not key:
        return None
    owned = client is None
    http = client or httpx.Client(timeout=20.0)
    try:
        response = http.get(KEY_URL, headers={"Authorization": f"Bearer {key}"})
        if response.status_code != 200:
            return None
        usage = response.json().get("data", {}).get("usage")
        return float(usage) if usage is not None else None
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if owned:
            http.close()


class KeyUsagePoller:
    """Факт по ключу без блокировки event loop: запрос в потоке, не чаще `interval_s`.

    Между опросами отдаётся последнее значение. Неудачный опрос не затирает
    прежнее значение: остановка по бюджету опирается на большее из двух чисел.
    """

    def __init__(
        self,
        interval_s: float = KEY_POLL_SECONDS,
        *,
        read: Callable[[], float | None] = read_key_usage,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._interval = interval_s
        self._read = read
        self._clock = clock
        self._value: float | None = None
        self._polled_at: float | None = None
        self.polls = 0

    async def current(self) -> float | None:
        now = self._clock()
        if self._polled_at is None or now - self._polled_at >= self._interval:
            self._polled_at = now
            self.polls += 1
            value = await asyncio.to_thread(self._read)
            if value is not None:
                self._value = value
        return self._value


class BudgetSnapshot(BaseModel):
    limit_usd: float
    logged_usd: float
    key_delta_usd: float | None
    spent_usd: float

    @property
    def exhausted(self) -> bool:
        return self.spent_usd >= self.limit_usd


def snapshot(
    limit: float, logged: float, key_now: float | None, key_start: float | None
) -> BudgetSnapshot:
    """Жёсткая остановка идёт по большему из двух чисел: лог приложения и факт по ключу."""

    delta = (
        key_now - key_start if key_now is not None and key_start is not None else None
    )
    return BudgetSnapshot(
        limit_usd=limit,
        logged_usd=logged,
        key_delta_usd=delta,
        spent_usd=max(logged, delta or 0.0),
    )


def may_start(snap: BudgetSnapshot, in_flight: int, avg_price: float) -> bool:
    """Новый прогон не начинать, если `потрачено + в_полёте × средняя_цена ≥ лимит`."""

    return snap.spent_usd + in_flight * avg_price < snap.limit_usd


def budget_limit(default: float) -> float:
    raw = os.environ.get(app.ENV_BUDGET_USD)
    return float(raw) if raw else default
