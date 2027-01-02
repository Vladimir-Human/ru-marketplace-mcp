"""TTL retrieval times, not response times; no real upstream or sleeps."""
# START_MODULE_CONTRACT
# PURPOSE: Exercise the real cache and observation scopes, including concurrent refresh and rejected loads.
# SCOPE: Only the monotonic clock and in-memory factories are controlled; no connector or transport.
# DEPENDS: pytest; mcp_core.cache,offer_context; stdlib asyncio,datetime.
# LINKS: M-CACHE; M-OFFER-CONTEXT; R-OFFER-FRESHNESS.cache; R-CACHE-AND-FAULT-ISOLATION.cache.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Test original receipts, hit ages, expiry, isolation, tracing and successful refresh only.
# END_MODULE_MAP

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from mcp_core.cache import TTLCache


@pytest.mark.req("R-OFFER-FRESHNESS.cache", "R-CACHE-AND-FAULT-ISOLATION.cache")
def test_get_and_get_entry_keep_the_original_receipt_even_for_none() -> None:
    from mcp_core.offer_context import observe_offers

    tick = 42.0
    cache: TTLCache[None] = TTLCache(ttl_s=10, clock=lambda: tick)
    before = datetime.now(UTC)
    cache.set("private query", None)  # No observer during the original fetch.
    after = datetime.now(UTC)
    tick += 3.75
    with observe_offers() as reads:
        assert cache.get_entry("private query") == (True, None)
        assert cache.get("private query") is None
    hit = reads.observation
    assert hit is not None and hit.cache_hit is True and hit.cache_age_s == 3.75
    assert before <= hit.fetched_at <= after
    assert hit.cache_expires_at == hit.fetched_at + timedelta(seconds=10)
    assert "private query" not in repr(reads)
    tick = 52.0
    with observe_offers() as expired:
        assert cache.get_entry("private query") == (False, None)
    assert expired.observation is None  # A miss by itself is not an observation.
    assert (cache.stats.hits, cache.stats.misses, cache.stats.expirations) == (2, 1, 1)


@pytest.mark.req("R-OFFER-FRESHNESS.cache")
@pytest.mark.parametrize("ttl", [0, 12])
async def test_load_records_a_receipt_even_when_caching_is_disabled(ttl: int) -> None:
    from mcp_core.offer_context import observe_offers

    cache: TTLCache[int] = TTLCache(ttl_s=ttl)

    async def price() -> int:
        return 170

    with observe_offers() as reads:
        assert await cache.get_or_fetch_with_status("a", price) == (170, False)
    load = reads.observation
    assert load is not None and load.cache_hit is False and load.cache_age_s is None
    assert load.fetched_at is not None and load.fetched_at.tzinfo is UTC
    assert load.cache_expires_at == (load.fetched_at + timedelta(seconds=ttl) if ttl else None)
    assert len(cache) == int(bool(ttl))


@pytest.mark.req("R-OFFER-FRESHNESS.cache", "R-CACHE-VALIDATED")
async def test_refresh_is_scoped_and_only_a_validated_load_replaces_the_last_good_card() -> None:
    from mcp_core.offer_context import observe_offers

    tick = 10.0
    cache: TTLCache[int] = TTLCache(ttl_s=60, clock=lambda: tick)
    cache.set("card", 100)
    tick += 20

    async def rejected() -> int:
        return -1

    with observe_offers(refresh=True) as reads:
        assert await cache.get_or_fetch("card", rejected, cache_if=lambda value: value > 0) == -1
    assert reads.observation is None
    with pytest.raises(TimeoutError), observe_offers(refresh=True):
        assert cache.get("card") is None
        raise TimeoutError
    with observe_offers() as prior:
        assert cache.get("card") == 100
    assert prior.observation.cache_age_s == 20
    with observe_offers(refresh=True) as refreshed:
        assert cache.get("card") is None
        cache.set("card", 120)
        assert cache.get("card") == 120  # A second read must not discard our own refresh.
    assert refreshed.observation.cache_hit is False
    tick += 2
    with observe_offers() as later:
        assert cache.get("card") == 120
    assert later.observation.cache_age_s == 2
    assert later.observation.fetched_at == refreshed.observation.fetched_at


@pytest.mark.req("R-OFFER-FRESHNESS.cache", "R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_concurrent_refresh_still_shares_a_single_load_and_isolates_the_waiter() -> None:
    from mcp_core.offer_context import observe_offers

    cache: TTLCache[int] = TTLCache(ttl_s=60)
    cache.set("card", 80)
    started, second = asyncio.Event(), asyncio.Event()
    loads = 0

    async def price() -> int:
        nonlocal loads
        loads += 1
        started.set()
        await second.wait()
        return 140

    async def check(waiter: bool):
        if waiter:
            await started.wait()
        with observe_offers(refresh=True) as reads:
            if waiter:
                second.set()
            assert await cache.get_or_fetch("card", price) == 140
        return reads.observation

    async with asyncio.timeout(3):
        first, other = await asyncio.gather(check(False), check(True))
    assert loads == 1 and first.cache_hit is False and other.cache_hit is True
    assert first.fetched_at == other.fetched_at


@pytest.mark.req("R-OFFER-FRESHNESS.cache")
async def test_nested_scopes_and_parallel_sources_never_exchange_observations() -> None:
    from mcp_core.offer_context import observe_offers

    tick = 5.0
    cache: TTLCache[str] = TTLCache(ttl_s=60, clock=lambda: tick)
    cache.set("a", "private value")
    tick += 10
    cache.set("b", "other value")
    tick += 7

    async def read_from_child(key: str) -> None:
        assert cache.get(key) is not None

    async def dispatch(key: str) -> float:
        with observe_offers() as reads:
            await asyncio.create_task(read_from_child(key))
        assert "private value" not in repr(reads)
        return reads.observation.cache_age_s

    with observe_offers() as outer:
        assert await asyncio.gather(dispatch("a"), dispatch("b")) == [17, 7]
        assert outer.observation is None
        cache.get("a")
        with observe_offers() as inner:
            cache.get("b")
        assert inner.observation.cache_age_s == 7 and outer.observation.cache_age_s == 17
        cache.get("b")
    assert outer.observation.cache_hit is True
    assert outer.observation.fetched_at is None and outer.observation.cache_age_s is None
    assert outer.observation.cache_expires_at is None  # No arbitrary last-read attribution.


@pytest.mark.req("R-OFFER-FRESHNESS.cache")
async def test_read_hook_receives_only_hit_and_age_for_counted_lookups() -> None:
    from mcp_core.offer_context import observe_cache_reads, observe_offers

    tick = 10.0
    seen: list[tuple[bool, float | None]] = []
    cache: TTLCache[int] = TTLCache(ttl_s=60, clock=lambda: tick)

    async def load() -> int:
        return 32

    def broken_observer(hit: bool, age_s: float | None) -> None:
        raise ValueError

    with observe_cache_reads(lambda hit, age_s: seen.append((hit, age_s))):
        with observe_offers():
            assert await cache.get_or_fetch("a", load) == 32
            tick += 8
            assert await cache.get_or_fetch("a", load) == 32
        assert cache.get("b") is None
        assert await TTLCache[int](ttl_s=0).get_or_fetch("a", load) == 32
    with observe_cache_reads(broken_observer):
        assert cache.get("a") == 32
    assert cache.get("a") == 32
    assert seen == [(False, None), (True, 8), (False, None), (False, None)]


@pytest.mark.req("R-OFFER-FRESHNESS.cache")
def test_nested_observer_does_not_disable_an_outer_card_refresh() -> None:
    from mcp_core.offer_context import observe_offers

    cache: TTLCache[int] = TTLCache(ttl_s=90)
    cache.set("card", 100)
    with observe_offers(refresh=True):
        with observe_offers() as nested:
            assert cache.get("card") is None
            cache.set("card", 150)
        assert nested.observation.cache_hit is False
        assert cache.get("card") == 150
    assert cache.get("card") == 150
