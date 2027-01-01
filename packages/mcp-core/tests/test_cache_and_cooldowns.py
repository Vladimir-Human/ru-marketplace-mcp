"""Offline tests for TTLCache edge cases, HostCooldowns, strict 429 no-retry, and cross-tier cooldown propagation.

All timing uses injected fake clocks and asyncio.Event gates — never real sleeps.
"""
# START_MODULE_CONTRACT
# PURPOSE: Verify shared single-flight reads, bounded retries and host cooldowns.
# SCOPE: In-memory caches and budgets, fake clocks and offline HTTP responses.
# DEPENDS: pytest; httpx; mcp_core.cache,errors,pacing,transport; stdlib asyncio.
# LINKS: M-CACHE; M-PACING; M-HTTP-TIER; M-CDP-BUDGET; R-CACHE-AND-FAULT-ISOLATION.
# KEYWORDS: partial response, Retry-After, refused request, simultaneous misses.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# FakeClock: Advance cache and cooldown time without waiting.
# _make_client: Route all requests to an in-memory handler.
# test_*flight* / test_factory_*: Verify coalescing and cleanup on error or cancellation.
# test_http_tier_*: Distinguish refusals from retryable failures even on a broken body.
# test_cross_tier_*: Check HTTP and navigation share refusal windows.
# END_MODULE_MAP

from __future__ import annotations

import asyncio

import httpx
import pytest
from mcp_core import cache as cache_mod
from mcp_core import pacing as pacing_mod
from mcp_core.cache import TTLCache
from mcp_core.errors import ErrorCode, RateLimitedError
from mcp_core.transport.cdp_budget import HostRefusingError, NavigationBudget
from mcp_core.transport.http_tier import get_text_budgeted, get_text_with_retries


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)


# ---------------------------------------------------------------- TTLCache ----


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_cache_stores_none_and_distinguishes_hit_from_miss():
    clock = FakeClock()
    cache: TTLCache[str | None] = TTLCache(ttl_s=60, clock=clock)
    calls = 0

    async def produce_none() -> str | None:
        nonlocal calls
        calls += 1
        return None

    assert cache.get_entry("k") == (False, None)
    assert await cache.get_or_fetch("k", produce_none) is None
    assert cache.get_entry("k") == (True, None)
    assert await cache.get_or_fetch("k", produce_none) is None
    assert calls == 1

    clock.advance(61.0)
    assert cache.get_entry("k") == (False, None)
    assert await cache.get_or_fetch("k", produce_none) is None
    assert calls == 2


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_single_flight_coalesces_same_key_and_runs_distinct_keys_in_parallel():
    cache: TTLCache[str] = TTLCache(ttl_s=60)
    k1_entered = asyncio.Event()
    k2_entered = asyncio.Event()
    release_k1 = asyncio.Event()
    calls: list[str] = []

    async def fetch_k1() -> str:
        calls.append("k1")
        k1_entered.set()
        await release_k1.wait()
        return "v1"

    async def fetch_k2() -> str:
        calls.append("k2")
        k2_entered.set()
        return "v2"

    t1 = asyncio.create_task(cache.get_or_fetch("k1", fetch_k1))
    try:
        await asyncio.wait_for(k1_entered.wait(), timeout=0.5)
        t1_dup = asyncio.create_task(cache.get_or_fetch("k1", fetch_k1))
        t2 = asyncio.create_task(cache.get_or_fetch("k2", fetch_k2))
        try:
            # Distinct key k2 must complete while k1 is still blocked in flight.
            assert await asyncio.wait_for(t2, timeout=0.5) == "v2"
            assert k2_entered.is_set()
        finally:
            release_k1.set()
            await asyncio.gather(t1, t1_dup, t2, return_exceptions=True)
        assert calls == ["k1", "k2"]
        assert not cache._key_locks
    finally:
        release_k1.set()
        if not t1.done():
            await asyncio.gather(t1, return_exceptions=True)


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_get_or_fetch_with_status_reports_live_vs_cached_and_coalesced():
    cache: TTLCache[str] = TTLCache(ttl_s=60)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return "ok"

    leader = asyncio.create_task(cache.get_or_fetch_with_status("k", factory))
    try:
        await asyncio.wait_for(entered.wait(), timeout=0.5)
    except TimeoutError:
        release.set()
        await leader  # surfaces AttributeError cleanly
        raise
    waiter = asyncio.create_task(cache.get_or_fetch_with_status("k", factory))
    await asyncio.sleep(0)
    release.set()

    first, second = await asyncio.gather(leader, waiter)
    third = await cache.get_or_fetch_with_status("k", factory)
    assert first == ("ok", False)
    assert second == ("ok", True)
    assert third == ("ok", True)
    assert calls == 1


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_factory_exception_releases_single_flight_and_recovers():
    cache: TTLCache[str] = TTLCache(ttl_s=60)
    entered = asyncio.Event()
    release = asyncio.Event()
    attempts = 0

    async def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            entered.set()
            await release.wait()
            raise RuntimeError("upstream boom")
        return "recovered"

    first = asyncio.create_task(cache.get_or_fetch("k", flaky))
    await entered.wait()
    second = asyncio.create_task(cache.get_or_fetch("k", flaky))
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(RuntimeError, match="upstream boom"):
        await first
    assert await second == "recovered"
    assert attempts == 2
    assert cache.get("k") == "recovered"
    assert not cache._key_locks


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_factory_cancellation_releases_single_flight_and_waiter_recovers():
    cache: TTLCache[str] = TTLCache(ttl_s=60)
    entered = asyncio.Event()
    hold = asyncio.Event()
    attempts = 0

    async def factory() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            entered.set()
            await hold.wait()
        return "fresh"

    leader = asyncio.create_task(cache.get_or_fetch("k", factory))
    await entered.wait()
    waiter = asyncio.create_task(cache.get_or_fetch("k", factory))
    await asyncio.sleep(0)

    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader

    assert await asyncio.wait_for(waiter, timeout=0.5) == "fresh"
    assert attempts == 2
    assert cache.get("k") == "fresh"
    assert not cache._key_locks


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_single_flight_context_manager_coalesces_and_cleans_up():
    cache: TTLCache[str] = TTLCache(ttl_s=60)
    entered = asyncio.Event()
    release = asyncio.Event()
    upstream = 0

    async def read() -> tuple[str, bool]:
        nonlocal upstream
        cached = cache.get("item")
        if cached is not None:
            return cached, True
        async with cache.single_flight("item"):
            cached = cache.get("item")
            if cached is not None:
                return cached, True
            upstream += 1
            entered.set()
            await release.wait()
            cache.set("item", "payload")
            return "payload", False

    t1 = asyncio.create_task(read())
    try:
        await asyncio.wait_for(entered.wait(), timeout=0.5)
    except TimeoutError:
        release.set()
        await t1  # surfaces AttributeError cleanly
        raise
    t2 = asyncio.create_task(read())
    await asyncio.sleep(0)
    release.set()

    r1, r2 = await asyncio.gather(t1, t2)
    assert r1 == ("payload", False)
    assert r2 == ("payload", True)
    assert upstream == 1
    assert not cache._key_locks


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
def test_normalize_cache_key_is_deterministic():
    normalize_cache_key = cache_mod.normalize_cache_key
    assert normalize_cache_key("search", "  iPhone   15 Pro ") == normalize_cache_key("SEARCH", "iphone 15 pro")
    assert normalize_cache_key("post", {"b": 2, "a": 1}) == normalize_cache_key("post", {"a": 1, "b": 2})
    assert normalize_cache_key("card", 123, None) != normalize_cache_key("card", "123", None)


# ----------------------------------------------- HostCooldowns & HTTP/CDP ----


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
def test_host_cooldowns_record_expire_never_shorten_and_match_wildcards():
    clock = FakeClock()
    cooldowns = pacing_mod.HostCooldowns(clock=clock)

    assert cooldowns.record("WWW.Citilink.RU.", 60.0) == pytest.approx(60.0)
    assert cooldowns.record("www.citilink.ru", 10.0) == pytest.approx(60.0)
    assert cooldowns.remaining("www.citilink.ru") == pytest.approx(60.0)

    matched = cooldowns.active_for_hosts(("citilink.ru", ".citilink.ru"), source="citilink")
    assert matched is not None
    assert matched.host == "www.citilink.ru"
    assert matched.remaining_s == pytest.approx(60.0)

    clock.advance(60.0)
    assert cooldowns.remaining("www.citilink.ru") == 0.0
    assert cooldowns.active_for_hosts(("citilink.ru", ".citilink.ru"), source="citilink") is None


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.no-retry-429")
async def test_http_tier_never_retries_429_even_if_caller_passes_429_in_retry_statuses():
    attempts = 0

    async def handler(_request):
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, text="too many requests")

    async with _make_client(handler) as client:
        status, text = await get_text_with_retries(
            client,
            "https://shop.test/search",
            max_bytes=1000,
            retries=3,
            backoff_s=0,
            retry_statuses=frozenset({429, 503}),
        )

    assert status == 429
    assert text == "too many requests"
    assert attempts == 1


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.no-retry-429", "R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
@pytest.mark.parametrize("mode", ["retries", "budgeted"])
@pytest.mark.parametrize("first_status", [429, 200])
async def test_http_tier_broken_body_preserves_429_but_retries_ordinary_read_error(mode, first_status):
    class CutBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"incomplete"
            raise httpx.ReadError("cut response body")

    cooldowns = pacing_mod.HostCooldowns(clock=FakeClock())
    attempts = 0

    async def handler(_request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(first_status, headers={"Retry-After": "45"}, stream=CutBody())
        return httpx.Response(200, text="recovered")

    url = "https://store.invalid/a"
    options = {"max_bytes": 1000, "retries": 1, "backoff_s": 0, "cooldowns": cooldowns}
    async with _make_client(handler) as client:
        if mode == "retries":
            status, text = await get_text_with_retries(client, url, **options)
        else:
            status, text, error = await get_text_budgeted(client, url, wall_timeout_s=3, **options)
            assert error is None

    if first_status == 429:
        assert (status, attempts, cooldowns.remaining("store.invalid")) == (429, 1, 45)
        assert not text, "never expose partial response bytes"
    else:
        assert (status, attempts, text) == (200, 2, "recovered")


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
@pytest.mark.parametrize("mode", ["retries", "budgeted"])
async def test_http_tier_429_retry_after_records_cooldown_and_fast_fails(mode):
    clock = FakeClock()
    cooldowns = pacing_mod.HostCooldowns(clock=clock)
    attempts = 0

    async def handler(_request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "45"}, text="slow down")
        return httpx.Response(200, text="ok")

    async with _make_client(handler) as client:
        if mode == "retries":
            status, _ = await get_text_with_retries(
                client, "https://api.test/a", max_bytes=1000, retries=2, backoff_s=0, cooldowns=cooldowns
            )
            assert status == 429
            with pytest.raises(RateLimitedError) as excinfo:
                await get_text_with_retries(
                    client, "https://api.test/b", max_bytes=1000, retries=2, backoff_s=0, cooldowns=cooldowns
                )
        else:
            status, _, err = await get_text_budgeted(
                client,
                "https://api.test/a",
                max_bytes=1000,
                wall_timeout_s=5,
                retries=2,
                backoff_s=0,
                cooldowns=cooldowns,
            )
            assert (status, err) == (429, None)
            with pytest.raises(RateLimitedError) as excinfo:
                await get_text_budgeted(
                    client,
                    "https://api.test/b",
                    max_bytes=1000,
                    wall_timeout_s=5,
                    retries=2,
                    backoff_s=0,
                    cooldowns=cooldowns,
                )

        assert excinfo.value.code == ErrorCode.RATE_LIMITED
        assert excinfo.value.retry_after_s == pytest.approx(45.0)
        assert attempts == 1, "second call during cooldown must not hit upstream"

        clock.advance(45.0)
        if mode == "retries":
            status2, text2 = await get_text_with_retries(
                client, "https://api.test/b", max_bytes=1000, retries=0, backoff_s=0, cooldowns=cooldowns
            )
            assert (status2, text2) == (200, "ok")
        else:
            status2, text2, err2 = await get_text_budgeted(
                client,
                "https://api.test/b",
                max_bytes=1000,
                wall_timeout_s=5,
                retries=0,
                backoff_s=0,
                cooldowns=cooldowns,
            )
            assert (status2, text2, err2) == (200, "ok", None)
        assert attempts == 2
        assert cooldowns.remaining("api.test") == 0.0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_cross_tier_cooldown_propagates_between_http_and_cdp():
    clock = FakeClock()
    cooldowns = pacing_mod.HostCooldowns(clock=clock)
    budget = NavigationBudget(
        max_concurrent=2, breaker_threshold=1, breaker_cooldown_s=90.0, clock=clock, cooldowns=cooldowns
    )
    http_attempts = 0

    async def handler(_request):
        nonlocal http_attempts
        http_attempts += 1
        return httpx.Response(429, headers={"Retry-After": "30"}, text="limited")

    # HTTP 429 -> CDP NavigationBudget fast-fails immediately.
    async with _make_client(handler) as client:
        status, _ = await get_text_with_retries(
            client, "https://shop.example/search", max_bytes=1000, retries=1, backoff_s=0, cooldowns=cooldowns
        )
        assert status == 429
        assert http_attempts == 1

        with pytest.raises(HostRefusingError) as cdp_exc:
            await budget.acquire("shop.example")
        assert cdp_exc.value.retry_after_s == pytest.approx(30.0)

        # CDP breaker open -> HTTP tier fast-fails immediately without sending a request.
        async with budget.slot("cdp-host.example") as slot:
            slot.refused(429)

        with pytest.raises(RateLimitedError) as http_exc:
            await get_text_with_retries(
                client, "https://cdp-host.example/item", max_bytes=1000, retries=1, backoff_s=0, cooldowns=cooldowns
            )
        assert http_exc.value.retry_after_s == pytest.approx(90.0)
        assert http_attempts == 1
