"""Offline tests for compare_prices fault isolation, pre-flight cooldown fast-fail, and cancellation hygiene.

Uses injected fake clocks and asyncio.Event gates — zero flaky sleeps.
"""

from __future__ import annotations

import asyncio

import pytest
from compare_connector import isolation, server
from compare_connector.models_output import MarketOffer
from mcp_core.errors import RateLimitedError, raise_tool_error
from mcp_core.pacing import HostCooldowns, host_cooldowns
from mcp_core.transport.cdp_budget import NavigationBudget


class FakeClock:
    def __init__(self, start: float = 2_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _offer(source: str, price: float, title: str = "товар") -> MarketOffer:
    return MarketOffer(source=source, product_id=f"{source}-1", title=title, price_rub=price)


def _stub_sources(monkeypatch: pytest.MonkeyPatch, impls: dict[str, object]) -> None:
    monkeypatch.setattr(server, "_SEARCH_IMPLS", impls)
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(impls, object()))


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_preflight_fast_fails_cooled_down_source_without_spawning_it(monkeypatch):
    clock = FakeClock()
    cooldowns = HostCooldowns(clock=clock)
    cooldowns.record("www.citilink.ru", 600.0, reason="rate_limited", status_code=429)
    monkeypatch.setattr(isolation, "host_cooldowns", lambda: cooldowns)
    monkeypatch.setattr(isolation, "navigation_budget", lambda: NavigationBudget(clock=clock, cooldowns=cooldowns))

    called: list[str] = []

    async def wb(query: str, limit: int) -> list[MarketOffer]:
        called.append("wildberries")
        return [_offer("wildberries", 1200.0)]

    async def citilink(query: str, limit: int) -> list[MarketOffer]:
        called.append("citilink")
        raise AssertionError("cooled-down source must never be spawned")

    _stub_sources(monkeypatch, {"wildberries": wb, "citilink": citilink})

    result = await server.compare_prices("чайник", sources=["wildberries", "citilink"])

    assert called == ["wildberries"]
    assert result.complete is False
    assert result.sources_ok == ["wildberries"]
    assert result.cheapest is not None and result.cheapest.price_rub == 1200.0
    outcomes = {o.source: o for o in result.source_outcomes}
    assert outcomes["wildberries"].observed_at.endswith("Z")
    citi = outcomes["citilink"]
    assert citi.status == "blocked"
    assert citi.error_code == "rate_limited"
    assert citi.retry_after_s == pytest.approx(600.0)
    assert citi.retryable is True
    assert citi.retryable_now is False
    assert citi.elapsed_ms == 0
    assert citi.observed_at == ""


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_preflight_fast_fails_open_cdp_breaker_without_spawning_source(monkeypatch):
    clock = FakeClock()
    cooldowns = HostCooldowns(clock=clock)
    budget = NavigationBudget(
        max_concurrent=2, breaker_threshold=1, breaker_cooldown_s=45.0, clock=clock, cooldowns=cooldowns
    )
    async with budget.slot("www.dns-shop.ru") as slot:
        slot.refused(429)

    monkeypatch.setattr(isolation, "host_cooldowns", lambda: cooldowns)
    monkeypatch.setattr(isolation, "navigation_budget", lambda: budget)

    called: list[str] = []

    async def wb(query: str, limit: int) -> list[MarketOffer]:
        called.append("wildberries")
        return [_offer("wildberries", 990.0)]

    async def dns(query: str, limit: int) -> list[MarketOffer]:
        called.append("dns")
        raise AssertionError("source with open CDP breaker must fail fast before spawning")

    _stub_sources(monkeypatch, {"wildberries": wb, "dns": dns})

    result = await server.compare_prices("чайник", sources=["wildberries", "dns"])

    assert called == ["wildberries"]
    outcomes = {o.source: o for o in result.source_outcomes}
    assert outcomes["dns"].status == "blocked"
    assert outcomes["dns"].error_code == "rate_limited"
    assert outcomes["dns"].retry_after_s == pytest.approx(45.0)
    assert outcomes["dns"].observed_at == ""


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation", "R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_rate_limited_outcome_propagates_cooldown_to_next_compare_call(monkeypatch):
    clock = FakeClock()
    cooldowns = HostCooldowns(clock=clock)
    monkeypatch.setattr(isolation, "host_cooldowns", lambda: cooldowns)
    monkeypatch.setattr(isolation, "navigation_budget", lambda: NavigationBudget(clock=clock, cooldowns=cooldowns))

    citilink_calls = 0

    async def wb(query: str, limit: int) -> list[MarketOffer]:
        return [_offer("wildberries", 1500.0)]

    async def citilink(query: str, limit: int) -> list[MarketOffer]:
        nonlocal citilink_calls
        citilink_calls += 1
        if citilink_calls == 1:
            raise_tool_error(RateLimitedError("citilink", retry_after_s=120.0))
        return [_offer("citilink", 1400.0)]

    _stub_sources(monkeypatch, {"wildberries": wb, "citilink": citilink})

    first = await server.compare_prices("чайник", sources=["wildberries", "citilink"])
    assert citilink_calls == 1
    assert {o.source: o.error_code for o in first.source_outcomes}["citilink"] == "rate_limited"

    # Inside cooldown window: fast-fails with ZERO upstream calls.
    clock.advance(30.0)
    second = await server.compare_prices("чайник", sources=["wildberries", "citilink"])
    assert citilink_calls == 1
    citi2 = next(o for o in second.source_outcomes if o.source == "citilink")
    assert citi2.status == "blocked"
    assert citi2.error_code == "rate_limited"
    assert citi2.retry_after_s == pytest.approx(90.0)
    assert citi2.elapsed_ms == 0

    # After cooldown expires: queries again and recovers.
    clock.advance(91.0)
    third = await server.compare_prices("чайник", sources=["wildberries", "citilink"])
    assert citilink_calls == 2
    assert third.complete is True
    assert third.cheapest is not None and third.cheapest.source == "citilink"


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_hanging_source_cancels_cleanly_under_overall_budget_without_dropping_fast_offers(monkeypatch):
    clock = FakeClock()
    cooldowns = HostCooldowns(clock=clock)
    monkeypatch.setattr(isolation, "host_cooldowns", lambda: cooldowns)
    monkeypatch.setattr(isolation, "navigation_budget", lambda: NavigationBudget(clock=clock, cooldowns=cooldowns))
    monkeypatch.setattr(server, "SOURCE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(server, "OVERALL_TIMEOUT_S", 0.05)

    fast_finished = asyncio.Event()
    slow_started = asyncio.Event()
    slow_cancelled = False
    never = asyncio.Event()

    async def fast_wb(query: str, limit: int) -> list[MarketOffer]:
        fast_finished.set()
        return [_offer("wildberries", 1100.0)]

    async def hanging_yandex(query: str, limit: int) -> list[MarketOffer]:
        nonlocal slow_cancelled
        slow_started.set()
        try:
            await never.wait()
            return []
        except asyncio.CancelledError:
            slow_cancelled = True
            raise

    _stub_sources(monkeypatch, {"wildberries": fast_wb, "yandex_market": hanging_yandex})

    result = await server.compare_prices("чайник", sources=["wildberries", "yandex_market"])

    assert fast_finished.is_set()
    assert slow_started.is_set()
    assert slow_cancelled is True, "hanging source task must be cancelled cleanly when budget expires"
    assert result.complete is False
    assert result.sources_ok == ["wildberries"]
    assert result.total_offers == 1
    assert result.cheapest is not None and result.cheapest.price_rub == 1100.0
    outcomes = {o.source: o for o in result.source_outcomes}
    assert outcomes["wildberries"].observed_at.endswith("Z")
    assert outcomes["yandex_market"].status == "timeout"
    assert outcomes["yandex_market"].error_code == "timeout"
    assert outcomes["yandex_market"].retryable is True
    assert outcomes["yandex_market"].observed_at == ""


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_unexpected_error_in_one_source_never_corrupts_sibling_offers_or_timestamps(monkeypatch):
    host_cooldowns().reset()
    monkeypatch.setattr(server, "OVERALL_TIMEOUT_S", None)

    async def wb(query: str, limit: int) -> list[MarketOffer]:
        return [_offer("wildberries", 900.0)]

    async def broken_ozon(query: str, limit: int) -> list[MarketOffer]:
        raise RuntimeError("unexpected parser crash")

    async def yandex(query: str, limit: int) -> list[MarketOffer]:
        return [_offer("yandex_market", 1050.0)]

    _stub_sources(monkeypatch, {"wildberries": wb, "ozon": broken_ozon, "yandex_market": yandex})

    result = await server.compare_prices("чайник", sources=["wildberries", "ozon", "yandex_market"])

    assert result.complete is False
    assert result.sources_ok == ["wildberries", "yandex_market"]
    assert [o.source for o in result.offers] == ["wildberries", "yandex_market"]
    outcomes = {o.source: o for o in result.source_outcomes}
    assert outcomes["wildberries"].observed_at.endswith("Z")
    assert outcomes["yandex_market"].observed_at.endswith("Z")
    assert outcomes["ozon"].status == "error"
    assert outcomes["ozon"].observed_at == ""
