"""An optional card check is still a call to the shop, not a second source.

START_MODULE_CONTRACT
PURPOSE: Exercise interruption and coverage across search, verification and subsequent requests.
SCOPE: Real comparison, basket, promotion and scan paths with typed offline store replies and temporary SQLite.
DEPENDS: compare_connector.server, watch_scan, deal_models, mcp_core.cache, errors, watchlist, Lenta and METRO models, FastMCP Client, pytest.
LINKS: M-COMPARE-BASKET; M-COMPARE-FRESHNESS; M-OFFER-FLOW; M-WATCH-SCAN; R-COMPARE-BASKET.interruption;
       R-OFFER-FRESHNESS.verification; R-GROCERY-WATCH.coverage; R-GROCERY-WATCH.storage; R-CHALLENGE-ACTION;
       M-COMPARE-DEALS; M-COMPARE-DEAL-FRESHNESS; R-COMPARE-GROCERY-DEALS.coverage; R-COMPARE-GROCERY-DEALS.history;
       R-GROCERY-TOOLS.dispatch.
KEYWORDS: verified shortlist, paused checkout, in-flight lookup, human confirmation, retry delay.
END_MODULE_CONTRACT
START_MODULE_MAP
  shops: Supply only the native connector boundaries, leaving selection, verification and outcomes intact.
  test_timed_basket_*: Exercise both directions of the search/card gate without priming a cache or host cooldown.
  test_*: Check partial comparisons and deals, request-local serialization and durable pauses before cancellation.
END_MODULE_MAP
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.deal_models import DealResult
from compare_connector.watch_scan import run_watchlist_scan
from fastmcp import Client
from lenta_connector.models_output import LentaCardResponse, LentaProduct, LentaSearchResponse
from mcp_core.cache import TTLCache
from mcp_core.errors import ChallengeRequiredError, RateLimitedError, TransportDownError, raise_tool_error
from mcp_core.tracing import metrics_snapshot
from mcp_core.watchlist import add_watch
from metro_connector.models_output import MetroCardResponse, MetroProductOut, MetroSearchResponse

from .test_grocery_tools import DEALS, _app

IDS = {"сыр": "101", "чай": "102", "кофе": "103"}
VERIFY = {"freshness": {"verify_before_recommendation": True, "verify_top_n": 2}}
ACTION = "Ask the user to finish this check in the retained Lenta tab."


def _challenge():
    return ChallengeRequiredError(
        "private card detail",
        provider="lenta",
        challenge_type="login",
        user_action=ACTION,
        handoff_id="synthetic_handle_42",
        handoff_expires_at="2030-01-01T00:00:00Z",
    )


def _listing(query):
    # Put METRO first on only the second line to exercise both orders of the shortlist.
    item = LentaProduct(
        product_id=IDS[query], title=query, store_id=42, in_stock=True, price_rub=70 if query == "чай" else 50
    )
    return LentaSearchResponse(query=query, region="R1", returned=1, items=[item])


@pytest.fixture
def shops(monkeypatch):
    calls = []

    async def lenta_search(query, **kwargs):
        calls.append(("search", query))
        return _listing(query)

    async def lenta_card(product_id_or_url):
        calls.append(("card", product_id_or_url))
        raise_tool_error(_challenge())

    async def metro_search(query, **kwargs):
        row = MetroProductOut(product_id=IDS[query], title=query, quoted_store_id=10, price_rub=60, in_stock=True)
        return MetroSearchResponse(store_id=10, items=[row])

    async def metro_card(item_id_or_url):
        return MetroCardResponse(
            product_id=item_id_or_url, store_id=10, quoted_store_id=10, price_rub=60, in_stock=True
        )

    monkeypatch.setenv("MARKETPLACE_SOURCES", "lenta,metro,magnit,compare")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.delenv("COMPARE_GROCERY_ZONES", raising=False)
    lenta = SimpleNamespace(lenta_search=lenta_search, lenta_card=lenta_card)
    metro = SimpleNamespace(metro_search=metro_search, metro_card=metro_card)
    monkeypatch.setattr(server, "SOURCES", {"lenta": lenta, "metro": metro})
    return calls, lenta, metro


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-CHALLENGE-ACTION")
@pytest.mark.parametrize("missing", [[], ["magnit"]])
async def test_card_challenge_keeps_listing_facts_and_other_source_failures(shops, missing):
    calls, _, _ = shops
    sources = ["lenta", "metro", *missing]
    plain = await server.compare_prices("сыр", sources=sources)
    assert calls == [("search", "сыр")] and plain.cheapest_comparable.source == "lenta"
    result = await server.compare_prices("сыр", sources=sources, options=VERIFY)
    assert calls[-2:] == [("search", "сыр"), ("card", "101")]
    assert result.cheapest_comparable.source == "metro"
    assert [(row.source, row.price_rub) for row in result.offers] == [("lenta", 50), ("metro", 60)]
    assert result.offers[0].freshness.verification_status == "verification_failed"
    assert not result.complete and result.sources_ok == ["metro"]
    refused, good, *others = result.source_outcomes
    assert good.status == "ok" and others == plain.source_outcomes[2:]
    assert refused.offers_returned == 1 and refused.observed_at and refused.location.store_keys == ["42"]
    assert refused.status == "blocked" and refused.error_code == "challenge_required"
    assert refused.requires_user_action and refused.retryable_now is False
    assert refused.retry_when == "after_user_confirmation" and refused.user_action == ACTION
    assert refused.handoff_id == "synthetic_handle_42" and refused.handoff_expires_at == "2030-01-01T00:00:00Z"
    assert "private card detail" not in result.model_dump_json()
    [partial] = [note for note in result.warnings if note.startswith("partial:")]
    assert all(name in partial for name in ["lenta", *missing])


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-OFFER-FRESHNESS.verification", "R-CHALLENGE-ACTION")
async def test_refusal_stops_before_cached_search_and_keeps_healthy_basket(shops, monkeypatch):
    calls, lenta, _ = shops
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "1")
    cache = TTLCache(ttl_s=300)
    for query in ("сыр", "чай"):
        cache.set(query, _listing(query))

    async def cached(query, **kwargs):
        calls.append(("search", query))
        return cache.get(query)

    lenta.lenta_search = cached
    result = await server.compare_basket(["сыр", "чай"], sources=["lenta", "metro"], options=VERIFY)
    assert calls == [("search", "сыр"), ("card", "101")] and cache.stats.hits == 1
    assert not result.complete and result.split_complete
    assert result.best_single_store == "metro" and result.best_single_store_total_rub == 120
    assert all(not row.complete and row.sources_failed == ["lenta"] for row in result.items)
    [pause] = [note for note in result.warnings if note.startswith("source_paused:")]
    assert "lenta" in pause and "login" in pause and ACTION in pause
    assert "private card detail" not in result.model_dump_json()

    # A new basket has its own access state. Exception text is not a typed human challenge.
    async def local_error(product_id_or_url):
        calls.append(("card", product_id_or_url))
        raise RuntimeError("challenge_required: private card detail")

    lenta.lenta_card = local_error
    calls.clear()
    next_basket = await server.compare_basket(["сыр", "чай"], sources=["lenta", "metro"], options=VERIFY)
    assert calls == [("search", "сыр"), ("card", "101"), ("search", "чай"), ("card", "102")]
    assert next_basket.complete and next_basket.best_single_store == "metro"
    assert not any(note.startswith("source_paused:") for note in next_basket.warnings)
    assert "private card detail" not in next_basket.model_dump_json()


@pytest.mark.req("R-TRACING.stages", "R-TRACING.metrics", "R-COMPARE-BASKET.interruption")
@pytest.mark.parametrize("reason", ["rate_limited", "challenge_required"])
async def test_one_card_pause_does_not_count_as_two_more_refused_searches(shops, monkeypatch, tmp_path, reason):
    """A paused line is incomplete to the caller, but never a second observed refusal."""
    calls, lenta, _ = shops
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "1")
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "1")
    monkeypatch.delenv("MCP_TRACE_MAX_SPANS", raising=False)

    async def limited(product_id_or_url):
        calls.append(("card", product_id_or_url))
        raise RateLimitedError("lenta", retry_after_s=600, message="private card detail")

    if reason == "rate_limited":
        lenta.lenta_card = limited
    request = {"items": ["сыр", "чай", "кофе"], "sources": ["lenta", "metro"], "options": VERIFY}
    counts = metrics_snapshot()["sources"].get("lenta", {}).get("statuses", {})
    async with Client(server.mcp) as client:
        reply = (await client.call_tool("compare_basket", request)).structured_content
    assert not reply["complete"] and reply["split_complete"] and reply["split_basket_total_rub"] == 180
    assert all(row["sources_failed"] == ["lenta"] for row in reply["items"])
    assert calls == [("search", "сыр"), ("card", "101")]
    after = metrics_snapshot()["sources"]["lenta"]["statuses"]
    assert after.get("skipped", 0) - counts.get("skipped", 0) == 2
    assert after.get("blocked", 0) == counts.get("blocked", 0)  # the single real search succeeded
    (path,) = tmp_path.glob("mcp-trace-*.json")
    trace = path.read_text(encoding="utf-8")
    assert "private card detail" not in trace and "synthetic_handle_42" not in trace
    spans = [s for s in json.loads(trace)["spans"] if s["stage"] == "source.request" and s["source"] == "lenta"]
    assert [s["status"] for s in spans] == ["ok", "skipped", "skipped"]
    assert all(s.get("error_code") == reason and not s.get("challenge_type") for s in spans[1:])


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize("queued", ["card", "search"])
async def test_timed_basket_card_pauses_later_reads_without_affecting_another_basket(shops, monkeypatch, queued):
    calls, lenta, metro = shops
    if queued == "search":
        monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "1")
    else:
        monkeypatch.delenv("COMPARE_BASKET_CONCURRENCY", raising=False)
    refused = asyncio.Event()
    checked = []
    healthy = metro.metro_card

    async def limited(product_id_or_url):
        calls.append(("card", product_id_or_url))
        if product_id_or_url == "101":
            refused.set()
            raise RateLimitedError("lenta", retry_after_s=600, message="private card detail")
        return LentaCardResponse(product_id="102", title="чай", store_id=42, region="R1", price_rub=70, in_stock=True)

    async def sibling(item_id_or_url):
        if item_id_or_url == "102":
            await refused.wait()  # METRO ranks first on line two; its Lenta card would run after the refusal.
        checked.append(item_id_or_url)
        return await healthy(item_id_or_url)

    lenta.lenta_card, metro.metro_card = limited, sibling
    queries, sources = ["сыр", "чай"], ["lenta", "metro"]
    async with asyncio.timeout(5):
        result = await server.compare_basket(queries, sources=sources, options=VERIFY)
    first = calls.copy()
    assert sorted(checked) == ["101", "102"]
    assert result.best_single_store == "metro" and result.best_single_store_total_rub == 120
    assert all(row.best_offer.freshness.verification_status == "card_verified" for row in result.items)

    # No host cooldown was supplied by search. A skipped read must not install one for the next basket.
    calls.clear()
    independent = await server.compare_basket(queries, sources=sources)
    assert calls == [("search", "сыр"), ("search", "чай")]
    assert independent.complete and independent.split_basket_total_rub == 110
    assert not any(note.startswith("source_paused:") for note in independent.warnings)

    searches = [("search", "сыр")] if queued == "search" else [("search", "сыр"), ("search", "чай")]
    assert first == [*searches, ("card", "101")], (first, checked, result.warnings)
    assert not result.complete and result.split_complete and result.split_basket_total_rub == 120
    assert all(not row.complete and row.sources_failed == ["lenta"] for row in result.items)
    [notice] = [note for note in result.warnings if note.startswith("source_paused:")]
    assert "lenta" in notice and "rate_limited" in notice and "retry" in notice and "600" in notice
    assert "confirmation" not in notice and "private card detail" not in result.model_dump_json()


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize("queued", ["search", "card"])
async def test_grocery_gate_covers_card_and_queued_call_but_not_other_stores(shops, monkeypatch, queued):
    calls, lenta, metro = shops
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "2")
    both_listed, checking, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    healthy_search, healthy_card = metro.metro_search, metro.metro_card
    lenta_search = lenta.lenta_search

    async def listing(query, **kwargs):
        result = await lenta_search(query, **kwargs)
        if query == "чай":
            both_listed.set()
        return result

    async def challenge(product_id_or_url):
        calls.append(("card", product_id_or_url))
        checking.set()
        await release.wait()
        raise _challenge()

    async def search(query, **kwargs):
        if query == "сыр":
            await both_listed.wait()  # Delay the first shortlist until both Lenta searches have returned.
        if query == "кофе":
            release.set()  # Line three must reach METRO while line one waits on Lenta.
        return await healthy_search(query, **kwargs)

    async def card(item_id_or_url):
        if item_id_or_url == "102":
            await checking.wait()
            if queued == "card":
                release.set()  # Line two already has the listing and will try its Lenta card next.
        return await healthy_card(item_id_or_url)

    lenta.lenta_search, lenta.lenta_card = listing, challenge
    metro.metro_search, metro.metro_card = search, card
    queries = ["сыр", "чай"] if queued == "card" else ["сыр", "чай", "кофе"]
    options = VERIFY if queued == "card" else {"freshness": {"verify_before_recommendation": True}}
    async with asyncio.timeout(5):
        result = await server.compare_basket(queries, sources=["lenta", "metro"], options=options)
    assert checking.is_set() and release.is_set()
    assert [v for kind, v in calls if kind == "card"] == ["101"]
    assert [v for kind, v in calls if kind == "search"] == ["сыр", "чай"]
    assert result.items[0].sources_failed == result.items[-1].sources_failed == ["lenta"]
    assert result.items[-1].best_offer.source == "metro"
    if queued == "search":
        assert result.items[0].best_offer is None  # The single card slot was spent on Lenta.


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-CHALLENGE-ACTION")
async def test_challenged_search_stops_a_card_for_an_already_returned_listing(shops, monkeypatch):
    calls, lenta, metro = shops
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "2")
    refused = asyncio.Event()
    healthy_search = metro.metro_search

    async def search(query, **kwargs):
        calls.append(("search", query))
        if query == "чай":
            refused.set()
            raise _challenge()
        return _listing(query)

    async def delayed(query, **kwargs):
        await refused.wait()
        return await healthy_search(query, **kwargs)

    lenta.lenta_search, metro.metro_search = search, delayed
    async with asyncio.timeout(5):
        result = await server.compare_basket(["сыр", "чай"], sources=["lenta", "metro"], options=VERIFY)
    assert calls == [("search", "сыр"), ("search", "чай")]
    assert all(not row.complete and row.sources_failed == ["lenta"] for row in result.items)
    assert result.best_single_store == "metro" and result.split_complete
    assert sum(ACTION in note for note in result.warnings) == 1


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-OFFER-FRESHNESS.verification")
async def test_timed_basket_search_stops_a_card_for_an_already_returned_listing(shops, monkeypatch):
    calls, lenta, metro = shops
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "2")
    refused = asyncio.Event()
    healthy = metro.metro_search

    async def search(query, **kwargs):
        calls.append(("search", query))
        if query == "чай":
            refused.set()
            raise_tool_error(TransportDownError("store unavailable", provider="lenta", retry_after_s=12.5))
        return _listing(query)

    async def delayed(query, **kwargs):
        await refused.wait()  # The first Lenta listing is ready, but its card has not started yet.
        return await healthy(query, **kwargs)

    lenta.lenta_search, metro.metro_search = search, delayed
    async with asyncio.timeout(5):
        result = await server.compare_basket(["сыр", "чай"], sources=["lenta", "metro", "magnit"], options=VERIFY)
    assert calls == [("search", "сыр"), ("search", "чай")], (calls, result.warnings)
    assert not result.complete and result.split_complete and result.best_single_store_total_rub == 120
    assert all(not row.complete and row.sources_failed == ["lenta", "magnit"] for row in result.items)
    [notice] = [note for note in result.warnings if note.startswith("source_paused:")]
    assert "lenta" in notice and "transport_down" in notice and "12.5" in notice and "confirmation" not in notice


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-CHALLENGE-ACTION", "R-OFFER-FRESHNESS.verification")
async def test_basket_reports_timed_and_human_recovery_separately_in_one_notice(shops, monkeypatch):
    calls, _, metro = shops
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "1")

    async def unavailable(item_id_or_url):
        calls.append(("metro", item_id_or_url))
        raise_tool_error(TransportDownError("private card detail", provider="metro", retry_after_s=90))

    metro.metro_card = unavailable
    result = await server.compare_basket(["сыр", "чай"], sources=["lenta", "metro"], options=VERIFY)
    [notice] = [note for note in result.warnings if note.startswith("source_paused:")]
    assert "lenta" in notice and "login" in notice and notice.count(ACTION) == 1 and "confirmation" in notice
    assert "metro" in notice and "transport_down" in notice and "retry" in notice and "90" in notice
    assert calls == [("search", "сыр"), ("card", "101"), ("metro", "101")]
    assert not result.complete and not result.split_complete and result.best_single_store_total_rub is None
    assert all(row.sources_failed == ["lenta", "metro"] for row in result.items)
    assert "private card detail" not in result.model_dump_json()


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-OFFER-FRESHNESS.verification")
async def test_basket_preserves_each_retry_delay_without_rounding_down(shops, monkeypatch):
    _, lenta, metro = shops
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "1")

    async def limited(product_id_or_url):
        raise RateLimitedError("lenta", retry_after_s=600.0001)

    async def unavailable(item_id_or_url):
        raise TransportDownError(provider="metro", retry_after_s=12.5)

    lenta.lenta_card, metro.metro_card = limited, unavailable
    result = await server.compare_basket(["сыр", "чай"], sources=["lenta", "metro"], options=VERIFY)
    [notice] = [note for note in result.warnings if note.startswith("source_paused:")]
    assert any("lenta" in part and "600.0001" in part for part in notice.split(";")), notice
    assert any("metro" in part and "12.5" in part for part in notice.split(";")), notice
    assert "confirmation" not in notice


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-CHALLENGE-ACTION", "R-OFFER-FRESHNESS.verification")
async def test_verification_pause_survives_watch_batches_until_matching_confirmation(shops, tmp_path):
    calls, _, _ = shops
    path = tmp_path / "watch.db"
    for query in ("сыр", "чай"):
        assert add_watch(path, query=query, sources=["lenta"], target_price_rub=100).ok

    first = await run_watchlist_scan(db_path=path, options=VERIFY)
    second = await run_watchlist_scan(db_path=path, options=VERIFY)
    assert calls == [("search", "сыр"), ("card", "101")]
    assert not first.complete and not second.complete and not first.events and not second.events
    assert [check.status for check in first.checks] == ["inconclusive", "skipped"]
    assert [check.status for check in second.checks] == ["skipped", "skipped"]
    token = first.checks[0].paused_sources["lenta"].confirmation
    for check in first.checks + second.checks:
        assert check.source_errors == {"lenta": "challenge_required"}
        assert token and check.paused_sources["lenta"].confirmation == token
    assert "private card detail" not in first.model_dump_json() + second.model_dump_json()
    confirmed = {**VERIFY, "confirmed_pauses": {"lenta": token}}
    later = await run_watchlist_scan(db_path=path, options=confirmed)
    assert calls == [("search", "сыр"), ("card", "101")] * 2
    assert later.checks[0].paused_sources["lenta"].confirmation != token


# START_BLOCK_CARD_RECOVERY
@pytest.mark.req("R-OFFER-FRESHNESS.verification")
async def test_timed_card_pause_keeps_the_quote_and_healthy_winner_without_a_human_step(shops):
    calls, lenta, _ = shops

    async def blocked(product_id_or_url):
        calls.append(("card", product_id_or_url))
        raise RateLimitedError("lenta", retry_after_s=600, message="private card detail")

    lenta.lenta_card = blocked
    result = await server.compare_prices("сыр", sources=["lenta", "metro"], options=VERIFY)
    assert calls == [("search", "сыр"), ("card", "101")]
    assert [(row.source, row.price_rub) for row in result.offers] == [("lenta", 50), ("metro", 60)]
    assert result.cheapest_comparable.source == "metro"
    assert not result.complete and result.sources_ok == ["metro"]
    refused, good = result.source_outcomes
    assert good.status == "ok" and refused.status == "blocked"
    assert refused.offers_returned == 1 and refused.observed_at and refused.location.store_keys == ["42"]
    assert refused.error_code == "rate_limited" and refused.retry_after_s == 600 and refused.retryable
    assert not refused.requires_user_action and not refused.user_action and not refused.handoff_id
    assert refused.retry_when != "after_user_confirmation" and "confirmation" not in refused.detail
    assert "private card detail" not in result.model_dump_json()


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-OFFER-FRESHNESS.verification")
async def test_timed_card_pause_starts_at_receipt_not_after_sibling_verification(shops, tmp_path):
    calls, lenta, metro = shops
    path = tmp_path / "watch.db"
    assert add_watch(path, query="сыр", sources=["lenta", "metro"], target_price_rub=100).ok
    now = datetime(2027, 1, 1, tzinfo=UTC)
    deadline = now + timedelta(seconds=600)
    healthy_card = metro.metro_card

    async def paused(product_id_or_url):
        calls.append(("card", product_id_or_url))
        raise TransportDownError("private card detail", provider="lenta", retry_after_s=600)

    async def slow(item_id_or_url):
        nonlocal now
        now += timedelta(seconds=10)
        return await healthy_card(item_id_or_url)

    lenta.lenta_card, metro.metro_card = paused, slow
    result = await run_watchlist_scan(db_path=path, options=VERIFY, clock=lambda: now)
    assert calls == [("search", "сыр"), ("card", "101")] and now == deadline - timedelta(seconds=590)
    [check] = result.checks
    assert not result.events and check.source_errors == {"lenta": "transport_down"}
    pause = check.paused_sources["lenta"]
    assert pause.retry_at == deadline and pause.confirmation is None
    assert "private card detail" not in result.model_dump_json()


@pytest.mark.req(
    "R-COMPARE-GROCERY-DEALS.coverage",
    "R-COMPARE-GROCERY-DEALS.history",
    "R-GROCERY-TOOLS.dispatch",
    "R-OFFER-FRESHNESS.verification",
    "R-CHALLENGE-ACTION",
)
@pytest.mark.parametrize("code", ["challenge_required", "rate_limited"])
@pytest.mark.parametrize("missing", [[], ["magnit"]])
async def test_deals_report_card_pause_once_with_listing_evidence_and_verified_sibling(
    shops, monkeypatch, tmp_path, code, missing
):
    monkeypatch.setenv("MARKETPLACE_GROCERY_TOOLS", "1")
    history = tmp_path / "history.db"
    monkeypatch.delenv("MCP_PRICE_HISTORY")
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(history))
    calls, lenta, metro = shops
    cache = TTLCache(ttl_s=60)
    common = {"title": "Сыр 250 г", "weight_g": 250, "in_stock": True, "old_price_rub": 100}
    sale = dict(product_id="201", quoted_store_id=10, price_rub=60, price_unit="per_item", is_promo=True, **common)

    async def listing(query, **kwargs):
        rows = [
            LentaProduct(product_id=pid, price_rub=p, store_id=42, **common) for pid, p in [("101", 50), ("102", 55)]
        ]
        result = LentaSearchResponse(query=query, region="R1", items=rows, returned=2)
        cache.set("lenta", result)
        return result

    async def blocked(product_id_or_url):
        calls.append(("lenta", product_id_or_url))
        if code == "challenge_required":
            raise_tool_error(_challenge())
        raise_tool_error(RateLimitedError("lenta", retry_after_s=60, message="private card detail"))

    async def other(**kwargs):
        result = MetroSearchResponse(store_id=10, items=[MetroProductOut(**sale)], returned=1)
        cache.set("metro", result)
        return result

    async def card(item_id_or_url):
        calls.append(("metro", item_id_or_url))
        return MetroCardResponse(store_id=10, **sale)

    lenta.lenta_search, lenta.lenta_card = listing, blocked
    metro.metro_search, metro.metro_card = other, card
    options = {
        "sources": ["lenta", "metro", *missing],
        "sort_by": "price",
        "freshness": {"verify_before_recommendation": True, "verify_top_n": 3},
    }
    async with Client(_app(server)) as client:
        response = await client.call_tool(DEALS, {"query": "сыр", "options": options})
    result = DealResult.model_validate(response.structured_content)
    assert calls == [("lenta", "101"), ("metro", "201")]
    assert [(p.source, p.promotion_verified) for p in result.promotions] == [("metro", True)]
    assert [(p.product_id, p.regular_price_rub) for p in result.alternatives] == [("101", 50), ("102", 55)]
    assert all("promotion_unverified" in p.reasons for p in result.alternatives)
    assert not history.exists()  # A verified sibling does not make this a complete sample.
    assert result.sources_failed == ["lenta", *missing] and result.offers_considered == 3
    refused, good, *absent = result.source_outcomes
    assert good.status == "ok" and [(s.source, s.status) for s in absent] == [(s, "not_installed") for s in missing]
    assert refused.observed_at and refused.offers_returned == 2 and refused.location.store_keys == ["42"]
    assert refused.status == "blocked" and refused.error_code == code and refused.retryable
    assert sum(note.startswith("partial_sources:") for note in result.warnings) == 1
    assert "private card detail" not in result.model_dump_json()
    if code == "challenge_required":
        assert refused.requires_user_action and refused.retryable_now is False and refused.challenge_type == "login"
        assert refused.retry_when == "after_user_confirmation" and refused.user_action == ACTION
        assert refused.handoff_id == "synthetic_handle_42" and refused.handoff_expires_at == "2030-01-01T00:00:00Z"
    else:
        assert refused.retry_after_s == 60 and not refused.requires_user_action and not refused.user_action
        assert "confirmation" not in refused.detail


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.storage", "R-CHALLENGE-ACTION")
async def test_received_card_challenge_survives_cancellation_during_sibling_check(shops, tmp_path):
    calls, _, metro = shops
    path = tmp_path / "watch.db"
    assert add_watch(path, query="сыр", sources=["lenta", "metro"], target_price_rub=100).ok
    later = add_watch(path, query="чай", sources=["lenta"], target_price_rub=100).watch
    entered = asyncio.Event()

    async def pending_card(item_id_or_url):
        entered.set()
        await asyncio.Event().wait()

    metro.metro_card = pending_card
    pending = asyncio.create_task(run_watchlist_scan(db_path=path, options=VERIFY))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert calls == [("search", "сыр"), ("card", "101")]
        # The pause is visible to an independent reader before cancellation, with no lock held during I/O.
        with closing(sqlite3.connect(path, timeout=0)) as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT source, reason, retry_at, confirmation FROM price_watch_pause").fetchall()
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT 1 FROM price_watch_scan").fetchall()
    result = await run_watchlist_scan(db_path=path, watch_id=later.watch_id, options=VERIFY)
    assert calls == [("search", "сыр"), ("card", "101")]
    assert not result.events and not result.complete and "private card detail" not in result.model_dump_json()
    [check] = result.checks
    assert check.status == "skipped" and check.source_errors == {"lenta": "challenge_required"}
    token = check.paused_sources["lenta"].confirmation
    assert token and saved == [("lenta", "challenge_required", None, token)]
    confirmed = {**VERIFY, "confirmed_pauses": {"lenta": token}}
    resumed = await run_watchlist_scan(db_path=path, watch_id=later.watch_id, options=confirmed)
    assert calls[-2:] == [("search", "чай"), ("card", "102")]
    assert resumed.checks[0].paused_sources["lenta"].confirmation != token


# END_BLOCK_CARD_RECOVERY
