"""Request-local receipts from the existing TTL cache. Never retain cache keys or payloads."""

# START_MODULE_CONTRACT
# PURPOSE: Collect TTL receipts for one source dispatch, optionally forcing a new validated read.
# SCOPE: Task-local metadata only; no second cache, connector imports, logging or I/O.
# DEPENDS: stdlib collections.abc,contextlib,contextvars,dataclasses,datetime,itertools.
# LINKS: M-OFFER-CONTEXT; M-CACHE; R-OFFER-FRESHNESS.cache; R-CACHE-AND-FAULT-ISOLATION.cache.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# CacheObservation/OfferContext: Keep one attributable receipt or explicitly unknown timing for mixed reads.
# observe_offers: Scope per-source collection and opt-in read-through refresh across child tasks.
# LoadReceipt: Remember the UTC receipt and relative load order, independent of TTL clock changes.
# observe_cache_reads/record_lookup: Report only the hit bit and monotonic age of counted lookups.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import count

__all__ = ["CacheObservation", "OfferContext", "observe_cache_reads", "observe_offers"]


# START_BLOCK_OFFER_OBSERVATION
@dataclass(frozen=True, slots=True)
class CacheObservation:
    cache_hit: bool | None
    fetched_at: datetime | None = None
    cache_age_s: float | None = None
    cache_expires_at: datetime | None = None


@dataclass(slots=True)
class OfferContext:
    """Shared by the tasks of one dispatch, including a child created by asyncio.wait_for."""

    _refresh_after: int
    _receipt: int = 0
    observation: CacheObservation | None = None
    finished_at: datetime | None = None

    def _add(self, serial: int, read: CacheObservation) -> None:
        previous = self.observation
        if previous is not None:
            if self._receipt != serial:
                # Multiple loads (e.g. search plus one card) cannot all be assigned
                # to every offer. Keep only facts common to all, never the last read.
                common = previous.cache_hit if previous.cache_hit is read.cache_hit else None
                self.observation = CacheObservation(cache_hit=common)
                self._receipt = 0
                return
            if previous.cache_hit is False:
                return  # A read-back of our own write is still a live load.
        self._receipt = serial
        self.observation = read


_active: ContextVar[OfferContext | None] = ContextVar("offer_context", default=None)
# Order, not wall time: a coalesced load completed after a refresh started
# remains reusable even if both events fall on the same clock tick.
_order = count(1)


# START_CONTRACT: observe_offers
# PURPOSE: Collect one source’s receipt, with an optional lower bound for a fresh card read.
# INPUTS: refresh rejects pre-existing hits in this scope only; ordinary validation still controls writes.
# OUTPUTS: A metadata-only summary, or no observation if no successful load or hit occurred.
# SIDE_EFFECTS: Restores the previous ContextVar on every exit; never evicts an old value on failure.
# END_CONTRACT: observe_offers
@contextmanager
def observe_offers(*, refresh: bool = False) -> Iterator[OfferContext]:
    parent = _active.get()
    # Nested instrumentation must not silently re-enable older hits inside a card refresh.
    minimum = parent._refresh_after if parent is not None and parent.finished_at is None else 0
    scope = OfferContext(next(_order) if refresh else minimum)
    token = _active.set(scope)
    try:
        yield scope
    finally:
        scope.finished_at = datetime.now(UTC)
        _active.reset(token)


@dataclass(frozen=True, slots=True)
class LoadReceipt:
    """One per successful cache insertion, even when no request is observing yet."""

    fetched_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    serial: int = field(default_factory=_order.__next__)

    def reusable(self) -> bool:
        scope = _active.get()
        return scope is None or scope.finished_at is not None or self.serial > scope._refresh_after

    def report(self, ttl_s: float, *, hit: bool = False, age_s: float | None = None) -> None:
        scope = _active.get()
        if scope is None or scope.finished_at is not None:
            return
        try:
            expiry = self.fetched_at + timedelta(seconds=ttl_s) if ttl_s > 0 else None
        except OverflowError:
            expiry = None  # A very large TTL need not have a representable calendar deadline.
        scope._add(self.serial, CacheObservation(hit, self.fetched_at, age_s, expiry))


# END_BLOCK_OFFER_OBSERVATION


# START_BLOCK_CACHE_TELEMETRY
_ReadObserver = Callable[[bool, float | None], None]
_observer: ContextVar[_ReadObserver | None] = ContextVar("cache_read_observer", default=None)


@contextmanager
def observe_cache_reads(observer: _ReadObserver) -> Iterator[None]:
    """Opt in to counted lookups in this task and its children, never keys or values."""
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)


def record_lookup(hit: bool, age_s: float | None = None) -> None:
    observer = _observer.get()
    if observer is not None:
        try:
            observer(hit, age_s)
        except Exception:
            pass  # Optional diagnostics must not change the result of a cache lookup.


# END_BLOCK_CACHE_TELEMETRY
