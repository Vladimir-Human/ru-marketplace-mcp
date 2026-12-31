"""Promotions belong to the fresh offer receipt, not the later comparison answer.

START_MODULE_CONTRACT
PURPOSE: Reproduce the native promotion path at two deliberately different UTC clocks.
SCOPE: Pinned Globus capture; temporary SQLite; no collector replacement or live traffic.
DEPENDS: compare_connector.server, isolation, freshness, deal_adapters, watch_scan; mcp_core.cache, offer_context.
LINKS: M-WATCH-SCAN; R-GROCERY-WATCH.promotions; R-OFFER-FRESHNESS.observation; R-COMPARE-GROCERY-DEALS.roles.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_native_*: Real collector and price comparison, followed by durable watch evaluation.
END_MODULE_MAP
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from compare_connector import freshness, isolation, server
from compare_connector.deal_adapters import collect_native
from compare_connector.watch_scan import run_watchlist_scan
from mcp_core import offer_context
from mcp_core.cache import TTLCache
from mcp_core.watchlist import add_watch

from .test_image_url import _fixture

QUERY = "кофе молотый"
FETCH = datetime(2026, 12, 30, 12, tzinfo=UTC)


@pytest.fixture
def globus_watch(monkeypatch, tmp_path):
    from globus_connector import server as globus

    monkeypatch.setenv("MARKETPLACE_SOURCES", "compare,globus")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    for key in (
        "MCP_PRICE_HISTORY_DB",
        "MARKETPLACE_PRICE_HISTORY_DB",
        "COMPARE_GROCERY_LOCATION",
        "COMPARE_EUR_RUB_RATE",
    ):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "watch.sqlite"
    assert add_watch(path, query=QUERY, sources=["globus"], target_price_rub=650).ok
    times = SimpleNamespace(fetched=FETCH, answered=FETCH + timedelta(seconds=1), checked=FETCH + timedelta(seconds=2))
    loads = []

    def fixed(name):
        class DateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return getattr(times, name).astimezone(tz)

        return DateTime

    async def captured(url, *, label):
        loads.append(label)
        return _fixture("globus", "search_coffee_live.html").read_text(encoding="utf-8")

    # Only the upstream HTML, local cache and the three module-local clocks are controlled.
    # The production adapter records terms, and observed_source transfers them to its exact copy.
    monkeypatch.setattr(globus, "_fetch_page_html", captured)
    monkeypatch.setattr(globus, "_cache", TTLCache(ttl_s=600))
    monkeypatch.setattr(server, "SOURCES", {"globus": globus})
    monkeypatch.setattr(offer_context, "datetime", fixed("fetched"))
    monkeypatch.setattr(isolation, "datetime", SimpleNamespace(datetime=fixed("answered"), UTC=UTC))
    monkeypatch.setattr(freshness, "datetime", fixed("checked"))
    return path, times, loads


@pytest.mark.req(
    "R-GROCERY-WATCH.promotions", "R-OFFER-FRESHNESS.observation", "R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES"
)
@pytest.mark.parametrize("product,conditional", [("339373_ST", False), ("704929_ST", True)])
async def test_native_promotion_is_bound_to_its_own_answer_and_emitted_at_the_load(globus_watch, product, conditional):
    db, times, loads = globus_watch
    with collect_native() as captured:
        comparison = await server.compare_prices(query=QUERY, sources=["globus"])
        (native,) = [c for c in captured.values() if c.offer.product_id == product]
        assert native.offer.freshness.fetched_at == FETCH
        assert native.observed_at == comparison.source_outcomes[0].observed_at == "2026-12-30T12:00:01Z"
        assert native.offer.store_key == "5011" and native.fresh is True
    opts = {"product_id": product, "store_key": "5011", "promotions_only": True, "unconditional_only": not conditional}
    if conditional:
        opts["loyalty_cards"] = ["globus"]
    answer = await run_watchlist_scan(db_path=db, options=opts, clock=lambda: times.checked)
    assert answer.complete and [e.event_type for e in answer.events] == ["promotion_started"]
    sale = answer.events[0]
    assert (sale.observed_at, sale.product_id, sale.store_key) == (FETCH, product, "5011")
    assert (sale.current_price_rub, sale.promotion_price_rub) == ((335.99, 299.99) if conditional else (645.99, 645.99))
    assert sale.real_savings_rub is None
    times.fetched += timedelta(hours=1)
    times.answered += timedelta(hours=1)
    times.checked += timedelta(hours=1)
    restarted = await run_watchlist_scan(db_path=db, options=opts, clock=lambda: times.checked)
    assert restarted.complete and not restarted.events and restarted.checks[0].last_triggered_at == FETCH
    assert loads == ["globus_search"] * 3


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-GROCERY-WATCH.identity", "R-OFFER-FRESHNESS.observation")
@pytest.mark.parametrize("fault", ["other_reply", "stale", "future", "before_load", "wrong_branch"])
async def test_native_timing_mismatch_never_authorizes_or_consumes_a_deal(globus_watch, fault):
    db, times, _ = globus_watch
    opts = {"product_id": "339373_ST", "store_key": "5011", "promotions_only": True}

    async def compare(**request):
        reply = await server.compare_prices(**request)
        if fault == "other_reply":
            reply.source_outcomes[0].observed_at = times.checked.isoformat()
        elif fault == "wrong_branch":
            row = next(o for o in reply.offers if o.product_id == "339373_ST")
            row.store_key = "5012"
        return reply

    if fault == "stale":
        times.fetched -= timedelta(hours=1)
    elif fault == "future":
        times.answered = times.checked + timedelta(seconds=1)
    elif fault == "before_load":
        times.answered = times.fetched - timedelta(seconds=1)
    skipped = await run_watchlist_scan(compare, db_path=db, options=opts, clock=lambda: times.checked)
    assert not skipped.complete and not skipped.events
    times.fetched, times.answered = FETCH, FETCH + timedelta(seconds=1)
    valid = await run_watchlist_scan(db_path=db, options=opts, clock=lambda: times.checked)
    assert [e.event_type for e in valid.events] == ["promotion_started"]


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-OFFER-FRESHNESS.observation", "R-FIXTURES")
async def test_native_direct_read_uses_the_same_uncached_proof_for_shelf_and_promotion(tmp_path, monkeypatch):
    from metro_connector import server as metro

    monkeypatch.setenv("MARKETPLACE_SOURCES", "compare,metro")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    for name in (
        "MCP_PRICE_HISTORY_DB",
        "MARKETPLACE_PRICE_HISTORY_DB",
        "COMPARE_GROCERY_LOCATION",
        "COMPARE_EUR_RUB_RATE",
    ):
        monkeypatch.delenv(name, raising=False)
    loads = []

    async def captured(method, url, *, json_body):
        loads.append((json_body["variables"]["storeId"], metro._BYPASS_CACHE.get()))
        return 200, _fixture("metro", "search_milk_live.json").read_text(encoding="utf-8")

    monkeypatch.setattr(metro, "_request_raw", captured)
    monkeypatch.setattr(metro._settings, "store_id", 10)
    monkeypatch.setattr(server, "SOURCES", {"metro": metro})
    db = tmp_path / "watch.sqlite"
    assert add_watch(db, query="молоко", sources=["metro"], target_price_rub=120).ok
    answer = await run_watchlist_scan(db_path=db, options={"product_id": "ekoniva-ultrapasterizovannoe-32-1l-bzmzh"})
    assert loads == [(10, True)] and not metro._BYPASS_CACHE.get()
    assert answer.complete and {e.event_type for e in answer.events} == {"target_price_reached", "promotion_started"}
    assert len({e.observed_at for e in answer.events}) == 1
    assert {e.current_price_rub for e in answer.events} == {119}
