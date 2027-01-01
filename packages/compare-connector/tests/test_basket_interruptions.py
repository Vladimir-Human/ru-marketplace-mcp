"""Independent refusals from parallel, non-grocery basket lines.

START_MODULE_CONTRACT
PURPOSE: Preserve both a human action and a source delay without suggesting a prohibited retry.
SCOPE: Public string baskets, offline search doubles, in-memory cooldowns and a synthetic clock.
DEPENDS: asyncio, types, pytest, compare_connector, mcp_core, Citilink and DNS output models.
LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.interruption; R-CHALLENGE-ACTION.
KEYWORDS: concurrent refusals, queued lookup, missing timer, partial coverage.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_concurrent_refusals_*: Force both receipt orders before checking the next independent basket.
  test_rate_limit_*: Distinguish zero, missing and positive timers and respect source retry policy.
END_MODULE_MAP
"""

import asyncio
from types import SimpleNamespace

import pytest
from citilink_connector.models_output import CitilinkSearchResponse
from compare_connector import isolation, server
from compare_connector.models_output import SourceOutcome
from dns_connector.models_output import DnsSearchItemOut, DnsSearchResponse
from mcp_core.errors import ChallengeRequiredError, RateLimitedError, raise_tool_error
from mcp_core.pacing import HostCooldowns, host_cooldowns

ITEMS = ["монитор", "принтер", "ноутбук", "планшет"]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("MARKETPLACE_SOURCES", "citilink,dns,compare")
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "1")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-CHALLENGE-ACTION")
@pytest.mark.parametrize("first", ["rate_limited", "challenge_required"])
@pytest.mark.parametrize("delay", [600, None])
@pytest.mark.parametrize("action", [None, "Ask the user to finish the check in the retained tab."])
async def test_concurrent_refusals_keep_both_actions_and_sibling_coverage(monkeypatch, first, delay, action):
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "2")
    now = 1000
    cooldowns = HostCooldowns(clock=lambda: now)
    monkeypatch.setattr(isolation, "host_cooldowns", lambda: cooldowns)
    started, next_line = asyncio.Event(), asyncio.Event()
    calls, replies, healthy = [], [], []
    errors = {
        "rate_limited": RateLimitedError("citilink", retry_after_s=delay),
        "challenge_required": ChallengeRequiredError("private detail", provider="citilink", user_action=action),
    }
    second = next(code for code in errors if code != first)

    async def citilink_search(query):
        calls.append(query)
        if query == ITEMS[0]:
            await started.wait()  # Both requests really reached the connector.
            code = first
        elif query == ITEMS[1]:
            started.set()
            await next_line.wait()  # The first refusal has freed a basket slot.
            code = second
        else:
            return CitilinkSearchResponse(query=query)
        replies.append(code)
        raise_tool_error(errors[code])

    async def dns_search(query):
        healthy.append(query)
        if query == ITEMS[2]:
            next_line.set()
        item = DnsSearchItemOut(product_id=query, title=query, price_rub=100)
        return DnsSearchResponse(query=query, count=1, items=[item])

    shops = {
        "citilink": SimpleNamespace(citilink_search=citilink_search),
        "dns": SimpleNamespace(dns_search=dns_search),
    }
    monkeypatch.setattr(server, "SOURCES", shops)
    async with asyncio.timeout(5):
        result = await server.compare_basket(ITEMS, sources=list(shops))
    assert replies == [first, second] and sorted(calls) == sorted(ITEMS[:2])
    assert sorted(healthy) == sorted(ITEMS)
    assert not result.complete and result.split_complete and result.split_basket_total_rub == 400
    assert result.best_single_store == "dns" and result.best_single_store_total_rub == 400
    assert all(not row.complete and row.sources_failed == ["citilink"] for row in result.items)
    active = cooldowns.active_for_hosts((), source="citilink")
    assert (active.remaining_s if active else None) == delay
    now += delay or 0
    independent = await server.compare_basket(ITEMS[2:], sources=list(shops))
    assert independent.complete and sorted(calls) == sorted(ITEMS)
    assert not any(note.startswith("source_paused:") for note in independent.warnings)

    [notice] = [note for note in result.warnings if note.startswith("source_paused:")]
    assert notice.count("rate_limited") == 1 and notice.count(action or "marketplace-mcp unblock citilink") == 1, notice
    assert "captcha" in notice and "confirmation" in notice and "dns" not in notice
    assert "private detail" not in result.model_dump_json()
    assert ("600s" in notice if delay else "unknown" in notice) and "retry after" not in notice, notice
    assert "call this tool again" not in notice and "do not retry" in notice, notice


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-CHALLENGE-ACTION")
@pytest.mark.parametrize(
    "instruction",
    [
        "Wait for the reported pause before checking the retained tab.",
        "Run `marketplace-mcp unblock dns` only after the reported delay.",
    ],
)
async def test_concurrent_refusals_keep_a_custom_action_even_with_the_standard_ending(monkeypatch, instruction):
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "2")
    action = instruction + " Then call this tool again after the user confirms it is done."
    started = asyncio.Event()

    async def dns_search(query):
        if query == ITEMS[0]:
            await started.wait()
            raise_tool_error(ChallengeRequiredError("check", provider="dns", user_action=action))
        started.set()
        raise_tool_error(RateLimitedError("dns", retry_after_s=13.0001))

    monkeypatch.setattr(server, "SOURCES", {"dns": SimpleNamespace(dns_search=dns_search)})
    async with asyncio.timeout(5):
        result = await server.compare_basket(ITEMS[:2], sources=["dns"])
    [notice] = [note for note in result.warnings if note.startswith("source_paused:")]
    assert notice.count(action) == 1 and "rate_limited" in notice and "13.0001s" in notice, notice
    assert "confirmation" in notice and "do not retry" not in notice


@pytest.mark.req("R-COMPARE-BASKET.interruption")
@pytest.mark.parametrize(("name", "delay"), [("citilink", 600), ("dns", 0), ("dns", None), ("dns", 12.5)])
async def test_rate_limit_reports_only_a_supplied_delay_and_respects_policy(monkeypatch, name, delay):
    calls = []

    async def limited(query):
        calls.append(query)
        raise_tool_error(RateLimitedError(name, retry_after_s=delay))

    monkeypatch.setattr(server, "SOURCES", {name: SimpleNamespace(**{f"{name}_search": limited})})
    result = await server.compare_basket(ITEMS, sources=[name])
    assert calls == ITEMS[:1] and all(row.sources_failed == [name] for row in result.items)
    [notice] = [note for note in result.warnings if note.startswith("source_paused:")]
    assert name in notice and "rate_limited" in notice and "confirmation" not in notice
    if delay is None:
        assert "unknown" in notice and "0s" not in notice
    else:
        assert f"{delay}s" in notice
    if not delay:
        assert host_cooldowns().active_for_hosts((), source=name) is None
        assert "retry after" not in notice and "retry now" not in notice
    elif name == "citilink":
        assert "do not retry" in notice and "retry after" not in notice
    else:
        assert "retry after 12.5s" in notice


@pytest.mark.req("R-COMPARE-BASKET.interruption")
async def test_rate_limit_respects_an_explicit_non_retryable_outcome(monkeypatch):
    # The ordinary rate-limit exception defaults to retryable; exercise the typed search boundary too.
    async def refused(name, query, limit):
        refusal = SourceOutcome(
            source=name, status="blocked", error_code="rate_limited", retryable=False, retry_after_s=8
        )
        return refusal, []

    monkeypatch.setattr(server, "SOURCES", {"dns": object()})
    monkeypatch.setattr(server, "_run_source", refused)
    result = await server.compare_basket(ITEMS, sources=["dns"])
    [notice] = [note for note in result.warnings if note.startswith("source_paused:")]
    assert "dns" in notice and "rate_limited" in notice and "8s" in notice
    assert "do not retry" in notice and "retry after" not in notice and "confirmation" not in notice
