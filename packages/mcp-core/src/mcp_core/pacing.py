"""Request pacing, refusal backoff, and cross-tier host cooldowns, shared by every connector.

Each connector used to carry its own three-line `_polite_wait`: a lock, a
monotonic timestamp, a sleep to keep requests `min_gap` apart. Eight copies of
the same idea, and none of them knew the difference between a request that
worked and one that got refused.

That gap is not academic. Verified live in July 2026: Taobao and DNS both went
healthy and then degraded to a parse failure and a transport refusal after a
burst of back-to-back selfcheck calls. Nothing was wrong with the parsers — the
marketplaces simply stopped answering a client that hammered them. Every open
implementation of these sources converges on the same habits, so they live here
once:

  * a floor on the gap between requests;
  * a longer gap after a refusal, because the polite response to "slow down"
    is to slow down;
  * a count of consecutive refusals, so a caller can tell a blip from a wall
    and say so instead of retrying into a ban;
  * a shared per-host/source cooldown registry (``HostCooldowns``) so an HTTP
    429 ``Retry-After`` or a CDP host breaker propagates across tiers and lets
    both transports and ``compare_prices`` fast-fail during the cooldown window
    instead of sending another upstream request.

Pure and dependency-free: the clock and the sleep are injectable, so the tests
run in microseconds rather than really waiting.
"""
# START_MODULE_CONTRACT
# PURPOSE: Space source requests, back off after refusals, and propagate per-host/source cooldown windows across HTTP, CDP, and comparison fan-outs.
# SCOPE: Per-source in-memory pacing, refusal counters, operator hints, and process-wide host cooldown tracking.
# DEPENDS: stdlib asyncio,collections.abc,dataclasses,math,random,time,typing; injectable clock/sleep.
# LINKS: M-PACING; M-HTTP-TIER; M-CDP-BUDGET; M-COMPARE-ISOLATION; R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Pacer: Hold shared source timing, lock and consecutive refusal state.
# Pacer.wait: Enforce the normal or one-shot jittered refusal gap.
# Pacer.record_success: Reset refusal count and pending penalty.
# Pacer.record_refusal: Increment refusal count and penalize the next wait.
# Pacer.rotation_hint: Explain when the source needs IP/session intervention.
# Pacer.reset: Clear pacing and refusal history.
# normalize_host: Canonicalize a hostname for cooldown lookups.
# source_cooldown_key: Build the canonical source-scoped cooldown key.
# CooldownEntry: Snapshot of one active host/source cooldown.
# HostCooldowns: Track active host/source cooldowns across HTTP and CDP tiers.
# host_cooldowns: Return the process-wide shared HostCooldowns registry.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import math
import random as _random
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CooldownEntry",
    "HostCooldowns",
    "Pacer",
    "host_cooldowns",
    "normalize_host",
    "source_cooldown_key",
]


# START_BLOCK_PACER
class Pacer:
    """Keeps one source's requests spaced out, and backs off when refused.

    One instance per marketplace, not per request: the point is to remember
    when this source was last touched. Safe to share across concurrent tool
    calls — the gap is enforced under a lock, so two callers cannot both decide
    that enough time has passed.
    """

    def __init__(
        self,
        min_gap: float,
        *,
        error_delay: float | None = None,
        rotation_threshold: int = 5,
        jitter: float = 0.25,
        random: Callable[[], float] | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        """Configure the pace for one source.

        ``error_delay`` defaults to twice ``min_gap``. The public parsers that
        survive on these marketplaces use roughly that ratio — mmparser waits
        1.8 s normally and 5 s after an error — and doubling keeps one knob
        instead of two for callers who do not care.

        ``rotation_threshold`` is the number of consecutive refusals after
        which ``should_rotate`` turns true. It changes no behaviour on its own;
        it exists so a connector can tell the operator "this is not a blip,
        change the IP or refresh the session" rather than silently retrying.

        ``jitter`` spreads the post-refusal delay by up to that fraction of it.
        Without jitter, every source in a fan-out refused at the same instant
        retries at the same instant — the lockstep that got them refused. The
        drawn factor is ``1 + jitter * random()``, so the delay is never shorter
        than ``error_delay``; ``random=lambda: 0.0`` reproduces the un-jittered
        value exactly, which is what the tests pin.
        """
        self.min_gap = max(0.0, float(min_gap))
        self.error_delay = max(self.min_gap, float(error_delay)) if error_delay is not None else self.min_gap * 2
        self.rotation_threshold = max(1, int(rotation_threshold))
        self.jitter = max(0.0, float(jitter))
        self._random = random or _random.random
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._lock = asyncio.Lock()
        self._last_request_at = 0.0
        self._consecutive_refusals = 0
        self._penalised = False

    async def wait(self, min_gap: float | None = None) -> None:
        """Block until enough time has passed since the previous request.

        ``min_gap`` overrides the configured gap for this call. Connectors pass
        their module-level value so an operator (or a test) can retune the pace
        at runtime without rebuilding the pacer.
        """
        gap = self.min_gap if min_gap is None else max(0.0, float(min_gap))
        if self._penalised:
            gap = max(gap, self.error_delay) * (1.0 + self.jitter * self._random())
        async with self._lock:
            elapsed = self._clock() - self._last_request_at
            if elapsed < gap:
                await self._sleep(gap - elapsed)
            self._last_request_at = self._clock()
            self._penalised = False

    def record_success(self) -> None:
        """A request came back with data. Forget the refusals before it."""
        self._consecutive_refusals = 0
        self._penalised = False

    def record_refusal(self) -> None:
        """A request was refused — a 401, 403, 429, or an anti-bot wall.

        Only count what the marketplace actively refused. A parse failure or a
        timeout is our problem or the network's, and slowing down does not fix
        either; miscounting them would make the pacer crawl for no reason.
        """
        self._consecutive_refusals += 1
        self._penalised = True

    @property
    def consecutive_refusals(self) -> int:
        return self._consecutive_refusals

    @property
    def should_rotate(self) -> bool:
        """Whether refusals have stopped looking like bad luck."""
        return self._consecutive_refusals >= self.rotation_threshold

    def rotation_hint(self) -> str:
        """A sentence for the operator, empty until rotation is warranted.

        Connectors append this to the error they already raise. It is the
        difference between "blocked, try again" and "blocked five times in a
        row — this address or session is burned".
        """
        if not self.should_rotate:
            return ""
        return (
            f"{self._consecutive_refusals} refusals in a row — this is a standing block, not a blip. "
            "Change the IP (a Russian residential or mobile address works where a datacenter one does not), "
            "or refresh the logged-in session in the scraping profile."
        )

    def reset(self) -> None:
        """Forget everything. For tests and for a deliberate session change."""
        self._last_request_at = 0.0
        self._consecutive_refusals = 0
        self._penalised = False


# END_BLOCK_PACER


# START_BLOCK_HOST_COOLDOWNS
def normalize_host(host: str) -> str:
    """Canonical lowercase host without trailing dots or whitespace."""
    return (host or "").strip().lower().rstrip(".")


def source_cooldown_key(source: str) -> str:
    """Canonical registry key for a source-scoped cooldown."""
    return f"source:{normalize_host(source)}"


def _host_matches_patterns(host: str, patterns: Collection[str]) -> bool:
    for raw in patterns:
        pat = normalize_host(raw)
        if not pat:
            continue
        if pat.startswith("."):
            if host == pat[1:] or host.endswith(pat):
                return True
        elif host == pat:
            return True
    return False


@dataclass(frozen=True, slots=True)
class CooldownEntry:
    """Read-only view of one active host or source cooldown."""

    host: str
    remaining_s: float
    reason: str
    status_code: int | None
    opens: int


@dataclass(slots=True)
class _CooldownRecord:
    until: float
    max_window_s: float
    reason: str
    status_code: int | None
    opens: int = 1


class HostCooldowns:
    """Process-local registry of active host and source cooldowns.

    Shared by the anonymous HTTP tier, the CDP navigation budget, and
    ``compare_prices`` so a 429 ``Retry-After`` or open host breaker recorded
    in one tier fast-fails subsequent calls across all tiers without sending
    another upstream request during the cooldown window.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock
        self._entries: dict[str, _CooldownRecord] = {}

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def record(
        self,
        host: str,
        retry_after_s: float,
        *,
        reason: str = "rate_limited",
        status_code: int | None = 429,
    ) -> float:
        """Record a cooldown for ``host``; never shortens a longer active pause."""
        key = normalize_host(host)
        if not key or isinstance(retry_after_s, bool):
            return 0.0
        try:
            delay = float(retry_after_s)
        except (OverflowError, TypeError, ValueError):
            return 0.0
        if not math.isfinite(delay) or delay <= 0.0:
            return 0.0
        now = self._now()
        candidate_until = now + delay
        if not math.isfinite(candidate_until):
            return 0.0
        existing = self._entries.get(key)
        if existing is not None and existing.until > now:
            if candidate_until > existing.until:
                existing.until = candidate_until
                existing.max_window_s = delay
                existing.reason = reason
                existing.status_code = status_code
            existing.opens += 1
            return min(existing.max_window_s, max(0.0, existing.until - now))
        self._entries[key] = _CooldownRecord(
            until=candidate_until,
            max_window_s=delay,
            reason=reason,
            status_code=status_code,
            opens=(existing.opens + 1) if existing is not None else 1,
        )
        return delay

    def record_source(
        self,
        source: str,
        retry_after_s: float,
        *,
        reason: str = "rate_limited",
        status_code: int | None = 429,
    ) -> float:
        """Record a cooldown scoped to a canonical marketplace source name."""
        key = normalize_host(source)
        if not key:
            return 0.0
        return self.record(source_cooldown_key(key), retry_after_s, reason=reason, status_code=status_code)

    def active(self, host: str) -> CooldownEntry | None:
        """Return the active cooldown for ``host``, pruning expired entries."""
        key = normalize_host(host)
        if not key:
            return None
        record = self._entries.get(key)
        if record is None:
            return None
        now = self._now()
        if now >= record.until:
            del self._entries[key]
            return None
        remaining = min(record.max_window_s, max(0.0, record.until - now))
        return CooldownEntry(
            host=key,
            remaining_s=remaining,
            reason=record.reason,
            status_code=record.status_code,
            opens=record.opens,
        )

    def remaining(self, host: str) -> float:
        """Remaining cooldown seconds for ``host`` (0.0 when inactive/expired)."""
        entry = self.active(host)
        return entry.remaining_s if entry is not None else 0.0

    def active_for_hosts(
        self,
        host_patterns: Collection[str],
        *,
        source: str | None = None,
    ) -> CooldownEntry | None:
        """Return the longest active cooldown matching ``source`` or any pattern in ``host_patterns``."""
        now = self._now()
        best: CooldownEntry | None = None
        expired: list[str] = []
        source_key = source_cooldown_key(source) if source else ""
        for key, record in list(self._entries.items()):
            if now >= record.until:
                expired.append(key)
                continue
            matched = (source_key and key == source_key) or (
                not key.startswith("source:") and _host_matches_patterns(key, host_patterns)
            )
            if not matched:
                continue
            remaining = min(record.max_window_s, max(0.0, record.until - now))
            entry = CooldownEntry(
                host=key,
                remaining_s=remaining,
                reason=record.reason,
                status_code=record.status_code,
                opens=record.opens,
            )
            if best is None or entry.remaining_s > best.remaining_s:
                best = entry
        for key in expired:
            self._entries.pop(key, None)
        return best

    def clear(self, host: str) -> None:
        """Forget any active cooldown for ``host``."""
        key = normalize_host(host)
        if key:
            self._entries.pop(key, None)

    def clear_source(self, source: str) -> None:
        """Forget any source-scoped cooldown for ``source``."""
        key = normalize_host(source)
        if key:
            self._entries.pop(source_cooldown_key(key), None)

    def reset(self) -> None:
        """Clear every recorded cooldown. For tests and deliberate session changes."""
        self._entries.clear()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Read-only view of currently active cooldowns."""
        now = self._now()
        out: dict[str, dict[str, Any]] = {}
        for key in sorted(self._entries):
            record = self._entries.get(key)
            if record is None:
                continue
            if now >= record.until:
                del self._entries[key]
                continue
            out[key] = {
                "remaining_s": round(min(record.max_window_s, max(0.0, record.until - now)), 3),
                "reason": record.reason,
                "status_code": record.status_code,
                "opens": record.opens,
            }
        return out


_SHARED_COOLDOWNS: HostCooldowns | None = None


def host_cooldowns() -> HostCooldowns:
    """Process-wide shared host/source cooldown registry."""
    global _SHARED_COOLDOWNS
    if _SHARED_COOLDOWNS is None:
        _SHARED_COOLDOWNS = HostCooldowns()
    return _SHARED_COOLDOWNS


# END_BLOCK_HOST_COOLDOWNS
