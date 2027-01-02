"""Fault isolation, pre-flight cooldown fast-fail, and bounded gather for ``compare_prices``.

One marketplace hanging, rate-limiting, or crashing must never stall or drop the
healthy marketplaces answering beside it. This module owns:

  * **Pre-flight fast-fail**: before spawning a task for a source, check the
    shared cross-tier ``HostCooldowns`` registry and CDP ``NavigationBudget``
    breaker. An already paused source returns a structured ``rate_limited``
    ``SourceOutcome`` immediately (``elapsed_ms=0``, ``observed_at=""``) with
    zero upstream I/O.
  * **Cooldown propagation**: apply each success or timed rate limit once on
    receipt. Waiting for a sibling must not clear a newer refusal or restart
    the refused source’s clock.
  * **Per-source & overall gather isolation**: each active source runs in its
    own task with its per-source ceiling, preserves its own ``observed_at``
    timestamp on completion, and cancels cleanly under an optional overall
    comparison budget without corrupting sibling offers.
"""
# START_MODULE_CONTRACT
# PURPOSE: Isolate marketplace faults in compare_prices via pre-flight fast-fail, cooldown propagation, per-source ceilings, and clean task cancellation.
# SCOPE: Async task orchestration and source outcome shaping; no ranking/decision logic, no direct HTTP/CDP calls, no stdout.
# DEPENDS: mcp_core.errors,logging,pacing,sources,tracing,transport.cdp_budget; compare_connector.adapt,models_output,source_error; stdlib asyncio,contextlib,contextvars,datetime,math,time,collections.abc.
# LINKS: M-COMPARE-ISOLATION; M-COMPARE; M-COMPARE-SOURCE-ERROR; M-TRACING; M-PACING; M-CDP-BUDGET; R-TRACING.stages; R-CACHE-AND-FAULT-ISOLATION.compare-isolation; R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation; R-COMPARE-PRICE-CONTEXT; R-COMPARE-FOREIGN-DETAIL.
# KEYWORDS: late sibling, retry window, skipped dispatch, task cancellation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# parse_optional_timeout: Parse an optional positive finite timeout env var.
# preflight_outcome: Fast-fail a source already in host cooldown or open CDP breaker before spawning it.
# record_outcome_cooldown: Apply a new receipt once, ignoring skipped dispatches and copies already handled.
# _run_adapter, begin_normalization: Split a successful native read from the real conversion until the adapter returns.
# run_isolated_source: Run one source under its per-source timeout with pre-flight fast-fail and structured outcome shaping.
# gather_sources: Fan out active sources concurrently with pre-flight fast-fail, optional overall budget, and clean task cancellation.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import ExitStack
from contextvars import ContextVar

from mcp_core.errors import ErrorCode
from mcp_core.logging import log_event
from mcp_core.pacing import HostCooldowns, host_cooldowns
from mcp_core.sources import BY_NAME, FOREIGN_CURRENCY_SOURCES
from mcp_core.tracing import current_trace, span
from mcp_core.transport.cdp_budget import NavigationBudget, navigation_budget

from compare_connector.adapt import OfferBatch
from compare_connector.models_output import MarketOffer, SourceOutcome
from compare_connector.source_error import _source_error

__all__ = [
    "begin_normalization",
    "gather_sources",
    "parse_optional_timeout",
    "preflight_outcome",
    "record_outcome_cooldown",
    "run_isolated_source",
]

_CANCEL_DRAIN_TIMEOUT_S = 1.0


def parse_optional_timeout(raw: str | None) -> float | None:
    """Parse an optional positive finite timeout value, returning None when unset/invalid."""
    if raw is None or not raw.strip():
        return None
    try:
        parsed = float(raw.strip())
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


# START_BLOCK_FAST_FAIL
def preflight_outcome(
    source: str,
    *,
    cooldowns: HostCooldowns | None = None,
    budget: NavigationBudget | None = None,
) -> tuple[SourceOutcome, list[MarketOffer]] | None:
    """Return a fast-fail outcome when ``source`` is already in cooldown or breaker-open."""
    spec = BY_NAME.get(source)
    hosts = spec.hosts if spec is not None else ()
    active_cooldowns = host_cooldowns() if cooldowns is None else cooldowns
    active_budget = navigation_budget() if budget is None else budget

    best_host = ""
    best_remaining = 0.0
    best_reason = "rate_limited"

    cd_entry = active_cooldowns.active_for_hosts(hosts, source=source)
    if cd_entry is not None and cd_entry.remaining_s > best_remaining:
        best_host = cd_entry.host
        best_remaining = cd_entry.remaining_s
        best_reason = cd_entry.reason

    cdp_pause = active_budget.active_pause_for_hosts(hosts, source=source)
    if cdp_pause is not None and cdp_pause[1] > best_remaining:
        best_host = cdp_pause[0]
        best_remaining = cdp_pause[1]
        best_reason = "cdp_breaker"

    if best_remaining <= 0.0:
        return None

    retry_after = round(best_remaining, 3)
    log_event(
        "compare.source_fast_failed",
        source=source,
        host=best_host,
        retry_after_s=retry_after,
        reason=best_reason,
    )
    outcome = SourceOutcome(
        source=source,
        status="blocked",
        detail=f"skipped before query: {source} cooling down ({best_host}, {retry_after:g}s remaining)",
        error_code=ErrorCode.RATE_LIMITED.value,
        retryable=True,
        retry_after_s=retry_after,
        retryable_now=False,
        retry_when="after_cooldown",
        elapsed_ms=0,
        observed_at="",
    )
    outcome._dispatch_skipped = True
    return outcome, []


def record_outcome_cooldown(
    source: str,
    outcome: SourceOutcome,
    *,
    cooldowns: HostCooldowns | None = None,
) -> None:
    """Apply a new source receipt once, whether isolated directly or returned by a custom runner."""
    if outcome._dispatch_skipped or outcome._cooldown_recorded:
        return
    active_cooldowns = host_cooldowns() if cooldowns is None else cooldowns
    if outcome.status == "ok":
        active_cooldowns.clear_source(source)
    elif (
        outcome.error_code == ErrorCode.RATE_LIMITED.value
        and outcome.retry_after_s is not None
        and math.isfinite(outcome.retry_after_s)
        and outcome.retry_after_s > 0
    ):
        active_cooldowns.record_source(source, outcome.retry_after_s, reason="rate_limited", status_code=429)
    else:
        return
    outcome._cooldown_recorded = True


# END_BLOCK_FAST_FAIL


# START_BLOCK_ISOLATED_SOURCE
_ADAPTER_SCOPE: ContextVar[ExitStack | None] = ContextVar("compare_adapter_scope", default=None)


async def _run_adapter(search_factory: Callable[[], Awaitable[list[MarketOffer]]]) -> list[MarketOffer]:
    """Keep both ends of the normalization span in the same task, inside wait_for."""
    if current_trace() is None:
        return await search_factory()
    with ExitStack() as scope:
        token = _ADAPTER_SCOPE.set(scope)
        try:
            return await search_factory()
        finally:
            _ADAPTER_SCOPE.reset(token)


def begin_normalization() -> None:
    """Start once after the native read. End on return, error or cancellation, before result validation."""
    scope = _ADAPTER_SCOPE.get()
    if scope is not None:
        _ADAPTER_SCOPE.set(None)
        scope.enter_context(span("result.normalize"))


def _format_success_outcome(
    name: str,
    offers: list[MarketOffer],
    observed_at: str,
    elapsed_ms: int,
) -> tuple[SourceOutcome, list[MarketOffer]]:
    priced = [offer for offer in offers if offer.price_rub is not None]
    detail = f"{len(offers)} results, {len(priced)} priced"
    if name in FOREIGN_CURRENCY_SOURCES:
        native_priced = [offer for offer in offers if offer.price_native is not None]
        currencies = "/".join(sorted({offer.currency.upper() for offer in native_priced}))
        unit = f" in {currencies}" if native_priced else ""
        detail = f"{len(offers)} results, {len(native_priced)} priced{unit} (not ranked)"
    warnings = offers.warnings if isinstance(offers, OfferBatch) else []
    native_healthy = offers.native_healthy if isinstance(offers, OfferBatch) else None
    region = offers.region if isinstance(offers, OfferBatch) else ""
    if not offers and native_healthy is False:
        warnings = [
            *warnings,
            "unhealthy_empty: the source answered with zero offers while its own diagnostics "
            "reported a problem, so this is not an honest no-result",
        ]
        return (
            SourceOutcome(
                source=name,
                status="unhealthy",
                observed_at=observed_at,
                region=region,
                detail=f"{detail} — native validation did not pass",
                warnings=warnings,
                offers_returned=0,
                elapsed_ms=elapsed_ms,
            ),
            offers,
        )
    return (
        SourceOutcome(
            source=name,
            status="ok",
            observed_at=observed_at,
            region=region,
            detail=detail,
            warnings=warnings,
            offers_returned=len(offers),
            elapsed_ms=elapsed_ms,
        ),
        offers,
    )


# START_CONTRACT: run_isolated_source
# PURPOSE: Query one marketplace under a per-source timeout with pre-flight cooldown fast-fail and structured error isolation.
# INPUTS: Canonical source name, zero-arg coroutine factory, positive per-source timeout, optional cooldowns/budget overrides.
# OUTPUTS: (SourceOutcome, list[MarketOffer]); never raises ordinary exceptions into sibling sources.
# SIDE_EFFECTS: Reads/updates HostCooldowns; cancels the source coroutine on timeout.
# END_CONTRACT: run_isolated_source
async def run_isolated_source(
    name: str,
    search_factory: Callable[[], Awaitable[list[MarketOffer]]],
    *,
    timeout_s: float,
    cooldowns: HostCooldowns | None = None,
    budget: NavigationBudget | None = None,
) -> tuple[SourceOutcome, list[MarketOffer]]:
    """Run one source safely, converting timeouts and exceptions into structured outcomes."""
    skipped = preflight_outcome(name, cooldowns=cooldowns, budget=budget)
    if skipped is not None:
        return skipped

    started = time.monotonic()
    try:
        offers = await asyncio.wait_for(_run_adapter(search_factory), timeout=timeout_s)
        # R-COMPARE-PRICE-CONTEXT: when compare received the answer; the payload's own clock is not used.
        observed_at = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")
    except TimeoutError:
        return (
            SourceOutcome(
                source=name,
                status="timeout",
                detail=f"no response within {timeout_s:.0f}s",
                error_code=ErrorCode.TIMEOUT.value,
                retryable=True,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            ),
            [],
        )
    except Exception as exc:
        outcome = SourceOutcome(
            source=name,
            **_source_error(exc),
            elapsed_ms=round((time.monotonic() - started) * 1000),
        )
        record_outcome_cooldown(name, outcome, cooldowns=cooldowns)
        return outcome, []

    with span("result.validate") as validation:
        outcome, result_offers = _format_success_outcome(
            name, offers, observed_at, round((time.monotonic() - started) * 1000)
        )
        if outcome.status == "unhealthy":
            validation.set_status("unhealthy", error_code="validation")
    record_outcome_cooldown(name, outcome, cooldowns=cooldowns)
    return outcome, result_offers


# END_BLOCK_ISOLATED_SOURCE


# START_BLOCK_ISOLATED_GATHER
async def _drain_cancelled(tasks: Sequence[asyncio.Task[tuple[SourceOutcome, list[MarketOffer]]]]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    if not tasks:
        return
    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=_CANCEL_DRAIN_TIMEOUT_S)
    except TimeoutError:
        log_event("compare.cancel_drain_timeout", pending=sum(1 for t in tasks if not t.done()))


# START_CONTRACT: gather_sources
# PURPOSE: Execute active marketplace sources concurrently with pre-flight fast-fail, optional overall budget, and clean cancellation.
# INPUTS: Ordered source names, per-source async runner, optional overall gather timeout, optional cooldowns/budget overrides.
# OUTPUTS: List of (SourceOutcome, list[MarketOffer]) matching the exact order of ``names``.
# SIDE_EFFECTS: Account for each receipt inside its task, trace skipped dispatches, cancel slow/abandoned tasks cleanly.
# END_CONTRACT: gather_sources
async def gather_sources(
    names: Sequence[str],
    runner: Callable[[str], Awaitable[tuple[SourceOutcome, list[MarketOffer]]]],
    *,
    overall_timeout_s: float | None = None,
    cooldowns: HostCooldowns | None = None,
    budget: NavigationBudget | None = None,
) -> list[tuple[SourceOutcome, list[MarketOffer]]]:
    """Fan out over ``names`` without letting one paused, crashing, or hanging source affect siblings."""
    results: dict[str, tuple[SourceOutcome, list[MarketOffer]]] = {}
    tasks: dict[str, asyncio.Task[tuple[SourceOutcome, list[MarketOffer]]]] = {}
    started = time.monotonic()
    overall_expired = False

    async def _invoke(source_name: str) -> tuple[SourceOutcome, list[MarketOffer]]:
        try:
            with span("source.request", source=source_name) as request:
                try:
                    outcome, offers = await runner(source_name)
                except asyncio.CancelledError:
                    if overall_expired:
                        request.set_status("timeout", error_code="timeout")
                    raise
                if outcome._dispatch_skipped:
                    request.set_status("skipped", error_code=outcome.error_code)
                else:
                    request.set_status(
                        outcome.status, error_code=outcome.error_code, challenge_type=outcome.challenge_type
                    )
        except Exception as exc:
            # Let the request span classify the original exception before shaping the custom runner’s reply.
            elapsed_ms = round((time.monotonic() - started) * 1000)
            outcome = SourceOutcome(source=source_name, **_source_error(exc), elapsed_ms=elapsed_ms)
            offers = []
        record_outcome_cooldown(source_name, outcome, cooldowns=cooldowns)
        return outcome, offers

    for name in dict.fromkeys(names):
        skipped = preflight_outcome(name, cooldowns=cooldowns, budget=budget)
        if skipped is not None:
            with span("source.request", source=name) as request:
                request.set_status("skipped", error_code=skipped[0].error_code)
            results[name] = skipped
            continue
        tasks[name] = asyncio.create_task(_invoke(name), name=f"compare:{name}")

    if not tasks:
        return [(results[name][0], list(results[name][1])) for name in names]

    try:
        if overall_timeout_s is not None and overall_timeout_s > 0:
            _done, pending = await asyncio.wait(tasks.values(), timeout=overall_timeout_s)
        else:
            _done, pending = await asyncio.wait(tasks.values())
    except BaseException:
        await _drain_cancelled(list(tasks.values()))
        raise

    if pending:
        overall_expired = True
        await _drain_cancelled(list(pending))

    elapsed_ms = round((time.monotonic() - started) * 1000)
    for name, task in tasks.items():
        if task in pending:
            results[name] = (
                SourceOutcome(
                    source=name,
                    status="timeout",
                    detail=f"overall comparison budget ({overall_timeout_s:g}s) exhausted",
                    error_code=ErrorCode.TIMEOUT.value,
                    retryable=True,
                    elapsed_ms=elapsed_ms,
                    observed_at="",
                ),
                [],
            )
            continue
        if task.cancelled():
            results[name] = (
                SourceOutcome(
                    source=name,
                    status="timeout",
                    detail="source task cancelled before completing",
                    error_code=ErrorCode.TIMEOUT.value,
                    retryable=True,
                    elapsed_ms=elapsed_ms,
                    observed_at="",
                ),
                [],
            )
            continue
        exc = task.exception()
        if exc is not None:
            if isinstance(exc, Exception):
                outcome = SourceOutcome(source=name, **_source_error(exc), elapsed_ms=elapsed_ms)
            else:
                outcome = SourceOutcome(
                    source=name,
                    status="error",
                    detail=f"unexpected {type(exc).__name__}",
                    elapsed_ms=elapsed_ms,
                )
            results[name] = (outcome, [])
            continue
        results[name] = task.result()

    return [(results[name][0], list(results[name][1])) for name in names]


# END_BLOCK_ISOLATED_GATHER
