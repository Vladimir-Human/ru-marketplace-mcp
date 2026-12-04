"""CDP navigation budget: bounded concurrency, per-host serialization, refusals.

Why this exists. Tab ownership (see ``chrome_cdp``) made a contended fan-out
*honest* — each source reports its own failure instead of one connector claiming
another's tab — but honest is not the same as working. Verified live 2026-09-11:
``compare_prices`` over six CDP sources crashed every navigation at once
(``ERR_ABORTED`` / ``TargetClosedError``) because six tabs were driven through
one Chrome simultaneously, while the same sources read fine one at a time. The
tab-ownership fixes did not remove that contention; they only stopped it from
being misattributed. This module removes it:

  * a **global** bound on how many CDP navigations may be in flight at once
    (default 3 — enough for a real fan-out, few enough that Chrome is not
    asked to drive more tabs than it can settle);
  * a **per-host** bound (default 1), because two navigations to the same
    marketplace compete for that site's own patience long before they compete
    for Chrome;
  * a **per-host breaker** on refusals, so a host that has started answering
    4xx is dropped for a cooldown instead of being hammered by the rest of the
    fan-out. The threshold follows the external WB observation that a burst of
    ten 4xx responses is a wall rather than bad luck.

Everything is injectable (clock, sleep, limits) so the tests exercise real
concurrency without real waiting. Nothing here knows about Playwright or CDP:
it is a budget, and ``open_page`` is the only caller that spends it.

The one thing that is not injectable is the queue wait itself: it is measured
with the real monotonic clock, because it is wall time an attempt spent waiting
for a permit. The injectable clock drives the breaker cooldowns, not the queue.
"""
# START_MODULE_CONTRACT
# PURPOSE: Bound concurrent CDP navigation, cool down repeatedly refusing hosts, and propagate shared cross-tier host cooldowns.
# SCOPE: Process-wide permits and host state; page lifetime does not hold permits.
# DEPENDS: stdlib asyncio,os,time,contextlib,dataclasses,collections.abc; M-ATTEMPT-DEADLINE; M-PACING; injectable clock/sleep.
# LINKS: M-CDP-BUDGET; M-ATTEMPT-DEADLINE; M-CHROME-CDP; M-TRANSPORT; M-PACING; R-CDP-QUEUE-CREDIT; R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _env_int: Select valid integer configuration or a default.
# _env_float: Select nonnegative cooldown configuration or a default.
# HostRefusingError: Report an open host breaker and remaining cooldown.
# Slot: Settle one outcome and release its permit idempotently.
# NavigationBudget: Manage global/per-host semaphores, refusal history, and shared host cooldowns.
# NavigationBudget.acquire: Fast-fail an open breaker or cooldown, take the host slot, then global, then re-check; lend queued seconds.
# NavigationBudget.record_cooldown: Record an explicit host cooldown into the shared cooldown registry.
# NavigationBudget.active_pause_for_hosts: Check whether any host pattern or source currently has an open breaker or active cooldown.
# NavigationBudget.slot: Release a permit when its context exits.
# NavigationBudget.snapshot: Report capacity and host breaker diagnostics.
# navigation_budget: Lazily construct the shared budget from environment knobs.
# budget_snapshot: Inspect the shared budget without navigating.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from mcp_core.pacing import HostCooldowns, host_cooldowns, normalize_host
from mcp_core.transport.attempt_deadline import current_attempt_credit

__all__ = [
    "HostRefusingError",
    "NavigationBudget",
    "Slot",
    "budget_snapshot",
    "navigation_budget",
]


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


class HostRefusingError(RuntimeError):
    """A host answered 4xx often enough that the breaker is open.

    Carries the host and the remaining cooldown so a connector can report
    "this source is refusing us, it was skipped on purpose" instead of a
    generic transport failure.
    """

    def __init__(self, host: str, retry_after_s: float, refusals: int) -> None:
        self.host = host
        self.retry_after_s = max(0.0, float(retry_after_s))
        self.refusals = int(refusals)
        super().__init__(f"CDP navigation to {host} is paused: {refusals} refusals in a row")


@dataclass
class _HostState:
    refusals: int = 0
    open_until: float = 0.0
    opens: int = 0


@dataclass
class Slot:
    """One navigation permit. Report the outcome so the breaker can learn."""

    host: str
    _budget: NavigationBudget = field(repr=False)
    _settled: bool = field(default=False, repr=False)
    _released: bool = field(default=False, repr=False)

    def ok(self) -> None:
        """The navigation produced a usable page: forget this host's refusals."""
        if self._settled:
            return
        self._settled = True
        self._budget._note_success(self.host)

    def refused(self, status: int | None = None) -> None:
        """The navigation was refused (4xx/5xx/block/auth) as reported by the caller.

        A challenge wall is *not* counted here: the page loaded, so the navigation
        succeeded, and recognising a wall is the connector's job — a page that shows a
        captcha is not a host refusing to talk to us.
        """
        if self._settled:
            return
        self._settled = True
        self._budget._note_refusal(self.host, status)

    def neutral(self) -> None:
        """The navigation ended for a reason that is neither success nor refusal.

        Our own host-policy rejection is not the host refusing us — but it is not
        proof the host is healthy either. Settling it as ``ok()`` used to wipe the
        host's accumulated refusals and close a legitimately open breaker, i.e. an
        event we caused could reset the host's record. (Independent review, 2026-09-18.)
        """
        if self._settled:
            return
        self._settled = True

    def release(self) -> None:
        """Give the slot back. Idempotent, and separate from the outcome.

        The permit covers the act of navigating, not the lifetime of the page: a
        retained challenge page lives for minutes and must not hold its host's
        slot while a human clears it.
        """
        if self._released:
            return
        self._released = True
        self._budget._release(self.host)


class NavigationBudget:
    """Global + per-host bounds for CDP navigations, with a refusal breaker.

    One instance per process (``navigation_budget()``); connectors never build
    their own, so a fan-out across sources shares one budget.
    """

    def __init__(
        self,
        *,
        max_concurrent: int = 3,
        per_host: int = 1,
        breaker_threshold: int = 10,
        breaker_cooldown_s: float = 60.0,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        cooldowns: HostCooldowns | None = None,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.per_host = max(1, int(per_host))
        self.breaker_threshold = max(1, int(breaker_threshold))
        self.breaker_cooldown_s = max(0.0, float(breaker_cooldown_s))
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._cooldowns = cooldowns if cooldowns is not None else HostCooldowns(clock=self._clock)
        self._global = asyncio.Semaphore(self.max_concurrent)
        self._hosts: dict[str, _HostState] = {}
        self._host_locks: dict[str, asyncio.Semaphore] = {}
        self._peak_in_flight = 0
        self._in_flight = 0
        self._waited = 0

    # ---------------------------------------------------------------- limits

    def _host_semaphore(self, host: str) -> asyncio.Semaphore:
        sem = self._host_locks.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self.per_host)
            self._host_locks[host] = sem
        return sem

    def _state(self, host: str) -> _HostState:
        state = self._hosts.get(host)
        if state is None:
            state = _HostState()
            self._hosts[host] = state
        return state

    def check(self, host: str) -> None:
        """Raise when this host's breaker or shared cooldown is open and still cooling down."""
        key = normalize_host(host)
        state = self._hosts.get(key)
        if state is not None and state.open_until > 0.0:
            now = self._clock()
            if now < state.open_until:
                # min(): float subtraction can exceed the cooldown by one ulp (60.00000000000006 on CI).
                raise HostRefusingError(key, min(self.breaker_cooldown_s, state.open_until - now), state.refusals)
            # Cooldown elapsed: give the host a fresh chance, keep the open count.
            state.open_until = 0.0
            state.refusals = 0
        cd = self._cooldowns.active(key)
        if cd is not None:
            refusals = state.refusals if (state is not None and state.refusals > 0) else max(1, cd.opens)
            raise HostRefusingError(key, cd.remaining_s, refusals)

    def record_cooldown(
        self,
        host: str,
        retry_after_s: float,
        *,
        status_code: int | None = 429,
        reason: str = "rate_limited",
    ) -> float:
        """Record an explicit host cooldown shared across CDP and HTTP tiers."""
        return self._cooldowns.record(host, retry_after_s, reason=reason, status_code=status_code)

    def active_pause_for_hosts(
        self,
        host_patterns: Collection[str],
        *,
        source: str | None = None,
    ) -> tuple[str, float, int] | None:
        """Return ``(host, remaining_s, refusals)`` if any matching host is paused."""
        now = self._clock()
        best: tuple[str, float, int] | None = None
        normalized_patterns = tuple(normalize_host(p) for p in host_patterns if normalize_host(p))
        for host, state in self._hosts.items():
            if state.open_until <= now:
                continue
            matched = any(
                (host == pat[1:] or host.endswith(pat)) if pat.startswith(".") else host == pat
                for pat in normalized_patterns
            )
            if not matched:
                continue
            remaining = min(self.breaker_cooldown_s, max(0.0, state.open_until - now))
            if best is None or remaining > best[1]:
                best = (host, remaining, state.refusals)
        cd = self._cooldowns.active_for_hosts(host_patterns, source=source)
        if cd is not None and (best is None or cd.remaining_s > best[1]):
            best = (cd.host, cd.remaining_s, max(1, cd.opens))
        return best

    async def acquire(self, host: str) -> Slot:
        """Take one navigation permit for ``host``.

        Order matters twice. The breaker is checked before any waiting, so an
        open host fails fast instead of queueing behind a wall. The host's slot
        is taken before the global one, so a request queued for a busy host does
        not hold global capacity that a request for a free host could use. After
        both waits the breaker is checked again: a request that queued while the
        breaker was still closed is refused exactly like a new one when its turn
        comes, and the permits it just took are given back.

        R-CDP-QUEUE-CREDIT: when the caller runs this navigation inside a
        ``bounded_attempt``, the seconds spent waiting here are lent back to
        that attempt's deadline — at most one timeout in total, so an attempt
        never runs longer than twice its timeout. A source that only waits for
        a free Chrome slot is not reported as a timeout while it queues. Without
        such an attempt (a direct tool call, a test driving the budget by
        hand) nothing changes.
        """
        key = (host or "").lower().rstrip(".")
        self.check(key)
        host_sem = self._host_semaphore(key)
        credit = current_attempt_credit()
        # The attempt's own deadline before this wait; 0.0 when no attempt runs.
        deadline_before = float(credit.timeout.when() or 0.0) if credit is not None else 0.0
        started = time.monotonic()
        if credit is not None:
            # The attempt's own deadline must not expire while it queues.
            credit.move_deadline(deadline_before + credit.left_s)
        host_held = False
        global_held = False
        try:
            await host_sem.acquire()
            host_held = True
            if self._global.locked():
                self._waited += 1
            await self._global.acquire()
            global_held = True
            self.check(key)
        except BaseException:
            # The breaker opened while this request queued, or the wait was
            # cancelled: nothing may stay held for a permit not handed out.
            if global_held:
                self._global.release()
            if host_held:
                host_sem.release()
            if credit is not None:
                # The wait never happened: the attempt keeps its own deadline.
                credit.move_deadline(deadline_before)
            raise
        if credit is not None:
            # The wait is over: lend it back to the attempt, once, and never
            # more than the credit the attempt still has.
            waited = time.monotonic() - started
            extra = min(waited, credit.left_s)
            credit.left_s -= extra
            credit.move_deadline(deadline_before + extra)
        self._in_flight += 1
        self._peak_in_flight = max(self._peak_in_flight, self._in_flight)
        return Slot(host=key, _budget=self)

    def _release(self, host: str) -> None:
        self._in_flight = max(0, self._in_flight - 1)
        self._host_semaphore(host).release()
        self._global.release()

    @asynccontextmanager
    async def slot(self, host: str) -> AsyncIterator[Slot]:
        """Permit held for the whole ``async with`` block.

        Convenience for callers whose work *is* the navigation. ``open_page``
        uses acquire/release instead, because the page it yields can outlive the
        navigation by minutes — holding a host's slot for that long would queue
        every other navigation to that marketplace behind a page waiting for a
        human.
        """
        slot = await self.acquire(host)
        try:
            yield slot
        finally:
            slot.release()

    # --------------------------------------------------------------- signals

    def _note_success(self, host: str) -> None:
        state = self._state(host)
        state.refusals = 0
        state.open_until = 0.0
        self._cooldowns.clear(host)

    def _note_refusal(self, host: str, status: int | None = None) -> None:
        state = self._state(host)
        state.refusals += 1
        if state.refusals >= self.breaker_threshold:
            state.open_until = self._clock() + self.breaker_cooldown_s
            state.opens += 1
            if self.breaker_cooldown_s > 0.0:
                self._cooldowns.record(host, self.breaker_cooldown_s, reason="cdp_breaker", status_code=status)

    # ------------------------------------------------------------ diagnostics

    def snapshot(self) -> dict[str, object]:
        """Read-only view of the budget — no tab is opened to answer this."""
        now = self._clock()
        hosts: dict[str, dict[str, object]] = {
            host: {
                "refusals": state.refusals,
                "open": state.open_until > now,
                "retry_after_s": round(max(0.0, state.open_until - now), 3),
                "opens": state.opens,
            }
            for host, state in sorted(self._hosts.items())
        }
        for host, cd in self._cooldowns.snapshot().items():
            if host.startswith("source:"):
                continue
            rem = float(cd["remaining_s"])
            existing = hosts.get(host)
            if existing is None:
                hosts[host] = {
                    "refusals": int(cd["opens"]),
                    "open": True,
                    "retry_after_s": round(rem, 3),
                    "opens": int(cd["opens"]),
                }
            elif not existing["open"] or rem > float(existing["retry_after_s"]):  # type: ignore[arg-type]
                existing["open"] = True
                existing["retry_after_s"] = round(rem, 3)
        return {
            "max_concurrent": self.max_concurrent,
            "per_host": self.per_host,
            "in_flight": self._in_flight,
            "peak_in_flight": self._peak_in_flight,
            "queued_waits": self._waited,
            "breaker_threshold": self.breaker_threshold,
            "breaker_cooldown_s": self.breaker_cooldown_s,
            "hosts": dict(sorted(hosts.items())),
        }

    def reset(self) -> None:
        """Forget every host's history. For tests and a deliberate session change."""
        self._hosts.clear()
        self._host_locks.clear()
        self._cooldowns.reset()
        self._peak_in_flight = 0
        self._waited = 0


_BUILT: NavigationBudget | None = None


def navigation_budget() -> NavigationBudget:
    """The process-wide budget, built from the environment on first use."""
    global _BUILT
    if _BUILT is None:
        _BUILT = NavigationBudget(
            max_concurrent=_env_int("CHROME_CDP_MAX_NAVIGATIONS", 3),
            per_host=_env_int("CHROME_CDP_PER_HOST_NAVIGATIONS", 1),
            breaker_threshold=_env_int("CHROME_CDP_BREAKER_4XX", 10),
            breaker_cooldown_s=_env_float("CHROME_CDP_BREAKER_COOLDOWN_S", 60.0),
            cooldowns=host_cooldowns(),
        )
    return _BUILT


def budget_snapshot() -> dict[str, object]:
    """Diagnostics for the process-wide budget (used by selfcheck-style tools)."""
    return navigation_budget().snapshot()
