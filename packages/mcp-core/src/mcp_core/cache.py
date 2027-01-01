"""In-process TTL cache for idempotent upstream reads.

Marketplace catalog data is read-mostly and an agent conversation tends to hit
the same SKU several times in a row ("what's the price", then "what do reviews
say", then a comparison). Caching those responses for a short window cuts
latency and — more importantly for unofficial endpoints — keeps request volume
low enough to stay under anti-bot radar.

Deliberately in-process and dependency-free: an MCP stdio server is a
single-user process, so a shared cache server would add operational weight for
no gain. Nothing here is persisted, so a restart always re-reads upstream.

Set ``*_CACHE_TTL=0`` (per connector) to disable caching entirely.
"""
# START_MODULE_CONTRACT
# PURPOSE: Cache idempotent reads with bounded LRU capacity, TTL expiry, normalized keys, and per-key single-flight coalescing.
# SCOPE: Process-local values (including None), counters, and per-key locks; no disk persistence or network policy.
# DEPENDS: mcp_core.offer_context; stdlib asyncio,collections,contextlib,dataclasses,math,time,typing.
# LINKS: M-CACHE; M-CORE; M-OFFER-CONTEXT; R-CACHE-VALIDATED; R-CACHE-AND-FAULT-ISOLATION.cache; R-OFFER-FRESHNESS.cache.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# normalize_cache_key: Canonicalize strings, mappings, and sequences into a deterministic hashable key.
# CacheStats: Count hits, misses, evictions and expirations; derive hit rate.
# _Entry: Bind the original UTC receipt to the same value and monotonic lifetime.
# TTLCache: Manage disabled caching, LRU access, None-safe lookups, invalidation and expiry.
# TTLCache.defer_set: Validate a batch before publishing its original per-load observations.
# TTLCache.single_flight: Serialize concurrent misses per key with leak-free exception/cancellation cleanup.
# TTLCache.get_or_fetch_with_status: Coalesce misses per key, store what cache_if accepts, and report cache hit status.
# TTLCache.get_or_fetch: Coalesce misses per key, await the factory, store what cache_if accepts.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypeVar, cast

from mcp_core.offer_context import LoadReceipt, record_lookup

T = TypeVar("T")

__all__ = ["CacheStats", "TTLCache", "normalize_cache_key"]


# START_BLOCK_KEY_NORMALIZATION
_MAX_KEY_DEPTH = 40


def _canonical_part(value: Any, *, _depth: int = 0) -> Hashable:
    if value is None:
        return ("none",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        if math.isnan(value):
            return ("float", "nan")
        return ("float", value)
    if isinstance(value, str):
        collapsed = " ".join(value.strip().split()).casefold()
        return ("str", collapsed)
    if _depth >= _MAX_KEY_DEPTH:
        return ("truncated", type(value).__name__)
    if isinstance(value, Mapping):
        items = sorted((str(k), _canonical_part(v, _depth=_depth + 1)) for k, v in value.items())
        return ("map", tuple(items))
    if isinstance(value, (list, tuple)):
        return ("seq", tuple(_canonical_part(v, _depth=_depth + 1) for v in value))
    if isinstance(value, (set, frozenset)):
        items_set = sorted((_canonical_part(v, _depth=_depth + 1) for v in value), key=repr)
        return ("set", tuple(items_set))
    return (type(value).__name__, str(value))


def normalize_cache_key(*parts: Any) -> tuple[Hashable, ...]:
    """Build a deterministic, hashable cache key from arbitrary call parameters.

    Strings are trimmed, internal whitespace collapsed, and casefolded; dicts are
    sorted by key; scalar types keep distinct tags so ``123`` and ``"123"`` or
    ``True`` and ``1`` never collide.
    """
    return tuple(_canonical_part(part) for part in parts)


# END_BLOCK_KEY_NORMALIZATION


@dataclass(slots=True)
class CacheStats:
    hits: int = 0
    misses: int = 0
    evictions: int = 0
    expirations: int = 0

    @property
    def lookups(self) -> int:
        return self.hits + self.misses

    @property
    def hit_rate(self) -> float:
        return self.hits / self.lookups if self.lookups else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "evictions": self.evictions,
            "expirations": self.expirations,
            "hit_rate": round(self.hit_rate, 3),
        }


@dataclass(slots=True)
class _KeySlot:
    lock: asyncio.Lock
    waiters: int = 0


@dataclass(slots=True)
class _Entry[T]:
    value: T
    stored_s: float
    ttl_s: float
    receipt: LoadReceipt

    def expired(self, now: float) -> bool:
        return self.stored_s + self.ttl_s <= now


# START_BLOCK_TTL_CACHE
class TTLCache[T]:
    """Bounded LRU cache whose entries expire after ``ttl_s`` seconds.

    ``ttl_s <= 0`` disables the cache: every lookup misses and nothing is
    stored, so callers need no conditional logic to turn caching off.
    """

    def __init__(
        self,
        *,
        ttl_s: float,
        max_entries: int = 256,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._ttl = float(ttl_s)
        self._max = max(1, int(max_entries))
        self._clock = clock
        self._data: OrderedDict[Hashable, _Entry[T]] = OrderedDict()
        self._key_locks: dict[Hashable, _KeySlot] = {}
        self.stats = CacheStats()

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    @property
    def enabled(self) -> bool:
        return self._ttl > 0

    @property
    def ttl_s(self) -> float:
        return self._ttl

    def __len__(self) -> int:
        return len(self._data)

    def _peek_live(self, key: Hashable) -> tuple[bool, T | None]:
        """Return ``(True, value)`` on live hit without counting a miss."""
        if not self.enabled:
            return False, None
        entry = self._data.get(key)
        if entry is None:
            return False, None
        now = self._now()
        if entry.expired(now):
            del self._data[key]
            self.stats.expirations += 1
            return False, None
        if not entry.receipt.reusable():
            return False, None
        self._data.move_to_end(key)
        self.stats.hits += 1
        elapsed = now - entry.stored_s
        age = elapsed if math.isfinite(elapsed) and elapsed >= 0 else None
        entry.receipt.report(entry.ttl_s, hit=True, age_s=age)
        record_lookup(True, age)
        return True, entry.value

    def get_entry(self, key: Hashable) -> tuple[bool, T | None]:
        """Return ``(hit, value)`` so callers can distinguish a cached ``None`` from a miss."""
        hit, value = self._peek_live(key)
        if not hit:
            self.stats.misses += 1
            record_lookup(False)
            return False, None
        return True, value

    def get(self, key: Hashable) -> T | None:
        """Return a live value, or ``None`` on miss/expiry."""
        hit, value = self.get_entry(key)
        return value if hit else None

    def set(self, key: Hashable, value: T) -> None:
        receipt = LoadReceipt()
        receipt.report(self._ttl)
        if not self.enabled:
            return
        self._store(key, _Entry(value, self._now(), self._ttl, receipt))

    def defer_set(self, key: Hashable, value: T) -> Callable[[], None]:
        """Capture load time now; publish only if the whole batch passes validation."""
        entry = _Entry(value, self._now(), self._ttl, LoadReceipt())

        def admit() -> None:
            entry.receipt.report(entry.ttl_s)
            current = self._data.get(key)
            if not self.enabled or entry.expired(self._now()):
                return
            if current is None or current.receipt.serial < entry.receipt.serial:
                self._store(key, entry)

        return admit

    def _store(self, key: Hashable, entry: _Entry[T]) -> None:
        self._data[key] = entry
        self._data.move_to_end(key)
        while len(self._data) > self._max:
            self._data.popitem(last=False)
            self.stats.evictions += 1

    def invalidate(self, key: Hashable) -> bool:
        return self._data.pop(key, None) is not None

    def clear(self) -> None:
        self._data.clear()

    def purge_expired(self) -> int:
        now = self._now()
        stale = [k for k, entry in self._data.items() if entry.expired(now)]
        for key in stale:
            del self._data[key]
        self.stats.expirations += len(stale)
        return len(stale)

    # START_CONTRACT: single_flight
    # PURPOSE: Serialize concurrent misses for the same key without blocking distinct keys.
    # INPUTS: Hashable cache key.
    # OUTPUTS: Async context manager holding a per-key asyncio.Lock.
    # SIDE_EFFECTS: Tracks active waiter count in _key_locks and removes empty slots on exit/error/cancel.
    # END_CONTRACT: single_flight
    @asynccontextmanager
    async def single_flight(self, key: Hashable) -> AsyncIterator[None]:
        """Coalesce concurrent misses for ``key`` while leaving distinct keys concurrent.

        Waiter refcounting guarantees ``_key_locks`` never leaks entries when a
        factory raises or a caller is cancelled while waiting or fetching.
        """
        if not self.enabled:
            yield
            return
        slot = self._key_locks.get(key)
        if slot is None:
            slot = _KeySlot(lock=asyncio.Lock())
            self._key_locks[key] = slot
        slot.waiters += 1
        try:
            async with slot.lock:
                yield
        finally:
            slot.waiters -= 1
            if slot.waiters == 0 and self._key_locks.get(key) is slot:
                del self._key_locks[key]

    async def get_or_fetch_with_status(
        self,
        key: Hashable,
        factory: Callable[[], Awaitable[T]],
        *,
        cache_if: Callable[[T], bool] | None = None,
    ) -> tuple[T, bool]:
        """Return ``(value, from_cache)`` using per-key single-flight coalescing.

        Stores ``None`` cleanly when ``cache_if`` accepts it (or is ``None``).
        If ``factory`` raises or is cancelled, nothing is stored and waiting
        callers cleanly retry on their turn.
        """
        if not self.enabled:
            self.stats.misses += 1
            record_lookup(False)
            value = await factory()
            LoadReceipt().report(self._ttl)
            return value, False
        hit, cached = self._peek_live(key)
        if hit:
            return cast(T, cached), True
        async with self.single_flight(key):
            hit, cached = self.get_entry(key)
            if hit:
                return cast(T, cached), True
            value = await factory()
            if cache_if is None or cache_if(value):
                self.set(key, value)
            return value, False

    async def get_or_fetch(
        self,
        key: Hashable,
        factory: Callable[[], Awaitable[T]],
        *,
        cache_if: Callable[[T], bool] | None = None,
    ) -> T:
        """Return the cached value or await ``factory`` to produce it.

        A per-key lock collapses concurrent misses for the same key into one
        upstream call while letting distinct keys execute in parallel.
        ``cache_if`` keeps a value the caller would reject out of the cache
        (R-CACHE-VALIDATED); it is still returned.
        """
        value, _ = await self.get_or_fetch_with_status(key, factory, cache_if=cache_if)
        return value


# END_BLOCK_TTL_CACHE
