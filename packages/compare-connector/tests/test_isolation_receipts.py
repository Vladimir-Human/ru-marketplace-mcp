"""Compare cooldowns follow source receipt order, not the completion order of the sibling groups.

START_MODULE_CONTRACT
PURPOSE: Detect replayed successes, re-dated refusals and invented dispatches.
SCOPE: Public baskets and isolated runners with in-memory searches, a manual clock and event gates.
DEPENDS: asyncio, json, pytest, compare_connector, mcp_core.errors,pacing,tracing,transport.cdp_budget.
LINKS: M-COMPARE-ISOLATION; M-COMPARE; R-CACHE-AND-FAULT-ISOLATION; R-TRACING.stages.
KEYWORDS: late sibling, retry window, no-I/O, copied receipt.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_late_sibling_*: A newer search refusal survives an older basket line completing last.
  test_runner_*: Only the original receipt sets the deadline, also for custom returns and errors.
  test_skips_*: Distinguish no-I/O results from equally fast genuine failures without changing the wire.
END_MODULE_MAP
"""

import asyncio
import json

import pytest
from compare_connector import isolation, server
from compare_connector.models_output import MarketOffer, SourceOutcome
from mcp_core.errors import RateLimitedError, raise_tool_error
from mcp_core.pacing import HostCooldowns
from mcp_core.tracing import trace_call
from mcp_core.transport.cdp_budget import NavigationBudget


@pytest.fixture
def pauses(monkeypatch):
    now = 1000.0

    def advance(seconds):
        nonlocal now
        now += seconds

    cooldowns = HostCooldowns(clock=lambda: now)
    budget = NavigationBudget(clock=lambda: now, cooldowns=cooldowns)
    monkeypatch.setattr(isolation, "host_cooldowns", lambda: cooldowns)
    monkeypatch.setattr(isolation, "navigation_budget", lambda: budget)
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    return cooldowns, advance


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation", "R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_late_sibling_cannot_clear_a_newer_basket_search_refusal(monkeypatch, pauses):
    cooldowns, advance = pauses
    calls = []
    sources = ["lenta", "metro"]
    earlier_answer, later_line = asyncio.Event(), asyncio.Event()

    async def lenta(query, limit):
        calls.append(query)
        if query == "tea":
            raise RateLimitedError("lenta", retry_after_s=600)
        return [MarketOffer(source="lenta", product_id=query, title=query, price_rub=40)]

    async def metro(query, limit):
        return [MarketOffer(source="metro", product_id=query, title=query, price_rub=50)]

    # Delay dispatch *before* taking METRO’s basket lock so line two can finish its whole gather.
    first = True

    async def schedule(names, runner, **kwargs):
        nonlocal first
        earlier, first = first, False

        async def gated(source):
            if earlier and source == "metro":
                await later_line.wait()
            if not earlier and source == "lenta":
                await earlier_answer.wait()
            reply = await runner(source)
            if earlier and source == "lenta":
                earlier_answer.set()
            return reply

        results = await isolation.gather_sources(names, gated, **kwargs)
        if not earlier:
            later_line.set()
        return results

    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "2")
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"lenta": lenta, "metro": metro})
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(sources, object()))
    with monkeypatch.context() as gates:
        gates.setattr(server, "gather_sources", schedule)
        async with asyncio.timeout(5):
            first_basket = await server.compare_basket(["milk", "tea"], sources=sources)
    assert calls == ["milk", "tea"]
    assert [row.sources_failed for row in first_basket.items] == [[], ["lenta"]]
    assert first_basket.best_single_store == "metro" and first_basket.split_complete

    advance(30)
    independent = await server.compare_basket(["rice", "beans"], sources=sources)
    assert calls == ["milk", "tea"], "the older success allowed a request during the 600-second pause"
    assert all(row.sources_failed == ["lenta"] for row in independent.items)
    assert independent.best_single_store_total_rub == 100 and independent.split_complete
    pause = cooldowns.active_for_hosts((), source="lenta")
    assert pause is not None and (pause.remaining_s, pause.opens) == (570, 1)

    advance(570)
    recovered = await server.compare_basket(["rice", "beans"], sources=sources)
    assert calls == ["milk", "tea", "rice", "beans"] and recovered.complete


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation", "R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
@pytest.mark.parametrize("runner", ["isolated", "returned", "raised"])
async def test_runner_starts_one_cooldown_at_receipt_before_siblings_finish(pauses, runner):
    cooldowns, advance = pauses
    received = asyncio.Event()
    at_receipt = []

    async def refused():
        raise RateLimitedError("lenta", retry_after_s=600)

    async def run(name):
        if name == "metro":
            await received.wait()
            at_receipt.append(cooldowns.active_for_hosts((), source="lenta"))
            advance(90)
            return SourceOutcome(source=name, status="ok"), []
        try:
            if runner == "isolated":
                outcome, offers = await isolation.run_isolated_source(name, refused, timeout_s=3)
                at_receipt.append(cooldowns.active_for_hosts((), source="lenta"))
                return outcome.model_copy(), offers
            if runner == "raised":
                raise_tool_error(RateLimitedError(name, retry_after_s=600))
            return SourceOutcome(source=name, status="blocked", error_code="rate_limited", retry_after_s=600), []
        finally:
            received.set()

    names = ["metro", "lenta", "metro"]
    async with asyncio.timeout(5):
        replies = await isolation.gather_sources(names, run, cooldowns=cooldowns)
    assert [row.source for row, _ in replies] == names
    row = replies[1][0]
    assert (row.status, row.error_code, row.retry_after_s) == ("blocked", "rate_limited", 600)
    assert "_cooldown_recorded" not in row.model_dump()
    assert at_receipt and all(pause and (pause.remaining_s, pause.opens) == (600, 1) for pause in at_receipt)
    pause = cooldowns.active_for_hosts((), source="lenta")
    assert pause is not None and (pause.remaining_s, pause.opens) == (510, 1)
    advance(510)
    assert cooldowns.active_for_hosts((), source="lenta") is None


@pytest.mark.req("R-TRACING.stages", "R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_skips_keep_wire_diagnostics_but_neither_dispatch_nor_reopen_cooldowns(pauses, monkeypatch, tmp_path):
    cooldowns, _ = pauses
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "1")
    monkeypatch.delenv("MCP_TRACE_MAX_SPANS", raising=False)

    async def forbidden():
        pytest.fail("a newly active cooldown must stop the inner dispatch")

    async def run(name):
        if name == "lenta":
            cooldowns.record_source(name, 600)  # Another caller paused it after the outer preflight.
            return await isolation.run_isolated_source(name, forbidden, timeout_s=3)
        challenge = name != "globus"
        row = SourceOutcome(
            source=name,
            status="blocked",
            error_code="challenge_required" if challenge else "rate_limited",
            challenge_type="captcha" if challenge else None,
            retry_after_s=30,
            elapsed_ms=0,
        )
        if name != "magnit":  # Genuine and skipped challenges can have identical public fields.
            row._dispatch_skipped = True
        return row.model_copy(), []

    async with trace_call("compare_prices"):
        replies = await isolation.gather_sources(["lenta", "metro", "globus", "magnit"], run)
    assert all(row.status == "blocked" and "_dispatch_skipped" not in row.model_dump() for row, _ in replies)
    assert [row.retry_after_s for row, _ in replies] == [600, 30, 30, 30]
    assert replies[1][0].challenge_type == replies[3][0].challenge_type == "captcha"
    [trace] = tmp_path.glob("*.json")
    spans = json.loads(trace.read_text(encoding="utf-8"))["spans"]
    actual = {
        s["source"]: (s["status"], s["error_code"], s.get("challenge_type"))
        for s in spans
        if s["stage"] == "source.request"
    }
    assert actual == {
        "lenta": ("skipped", "rate_limited", None),
        "metro": ("skipped", "challenge_required", None),
        "globus": ("skipped", "rate_limited", None),
        "magnit": ("blocked", "challenge_required", "captcha"),
    }
    pause = cooldowns.active_for_hosts((), source="lenta")
    assert pause is not None and pause.opens == 1
    assert cooldowns.active_for_hosts((), source="globus") is None
