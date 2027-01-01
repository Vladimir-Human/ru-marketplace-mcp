"""Pagination metadata must not date or obscure a Wildberries quote."""

# START_MODULE_CONTRACT
# PURPOSE: Check search payload timing, strict comparison and pagination through the real WB adapter.
# SCOPE: Synthetic v9 transport, isolated caches and deterministic clocks; no live, browser or history I/O.
# DEPENDS: pytest; httpx; wb_connector.server; mcp_core.cache,offer_context; compare_connector.server,freshness.
# LINKS: M-WB; M-OFFER-CONTEXT; M-COMPARE-FRESHNESS; R-OFFER-FRESHNESS.cache; R-OFFER-FRESHNESS.observation; R-OFFER-FRESHNESS.policy.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# wb_v9: Serve two distinct priced pages and a repeat of the first.
# test_wb_page_one_*: A strict comparison reuses the original receipt without refetching.
# test_wb_pagination_*: Ignore a fingerprint hit, but never merge genuinely different payload receipts.
# test_wb_fingerprint_*: A pagination write cannot establish the age of an unvalidated listing.
# END_MODULE_MAP

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from compare_connector import freshness, server
from mcp_core import offer_context
from mcp_core.cache import TTLCache
from wb_connector import server as wb

START = datetime(2026, 12, 1, 10, tzinfo=UTC)


@pytest.fixture
def wb_stock():
    return {"totalQuantity": 8}


@pytest.fixture
def wb_v9(monkeypatch, wb_stock):
    pages = []

    class Clock(datetime):
        elapsed = 0

        @classmethod
        def now(cls, tz):
            return START + timedelta(seconds=cls.elapsed)

    def respond(request):
        assert request.url.host == "search.wb.ru" and request.url.path.endswith("/v9/search")
        page = int(request.url.params["page"])
        pages.append(page)
        first_id = 201 if page == 2 else 101
        products = [
            {
                "id": first_id + i,
                "name": "Kettle",
                **wb_stock,
                "sizes": [{"price": {"product": 100_000 + i * 10_000}}],
            }
            for i in range(3)
        ]
        return httpx.Response(200, json={"products": products, "total": 6})

    async def read(url):
        response = respond(httpx.Request("GET", url))
        return response.status_code, response.text, None

    async def no_wait():
        pass

    monkeypatch.setenv("WB_API_MODE", "web")
    monkeypatch.setenv("MARKETPLACE_SOURCES", "wildberries")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    monkeypatch.setattr(wb, "_settings", wb._settings.model_copy(update={"transport": "api", "dom_fallback": False}))
    monkeypatch.setattr(wb, "_polite_wait", no_wait)
    monkeypatch.setattr(wb, "_impersonated_get_text", read)
    monkeypatch.setattr(wb, "_wb_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(wb, "_cache", TTLCache(ttl_s=120, clock=lambda: Clock.elapsed))
    monkeypatch.setattr(wb, "_page1_fingerprints", TTLCache(ttl_s=300, clock=lambda: Clock.elapsed))
    monkeypatch.setattr(offer_context, "datetime", Clock)
    monkeypatch.setattr(freshness, "datetime", Clock)
    return pages, Clock


@pytest.mark.req("R-OFFER-FRESHNESS.cache", "R-OFFER-FRESHNESS.observation", "R-OFFER-FRESHNESS.policy")
async def test_wb_page_one_keeps_the_v9_receipt_on_load_and_reuse(wb_v9):
    pages, clock = wb_v9
    options = {"freshness": {"require_fresh": True, "max_age_s": 300}}
    first = await server.compare_prices("Kettle", sources=["wildberries"], options=options)
    clock.elapsed = 17
    cached = await server.compare_prices("Kettle", sources=["wildberries"], options=options)

    assert pages == [1]
    for result, hit, age in ((first, False, None), (cached, True, 17)):
        assert {row.product_id: row.price_rub for row in result.offers} == {"101": 1000, "102": 1100, "103": 1200}
        for row in result.offers:
            data = row.freshness
            assert data.fetched_at == START and data.cache_expires_at == START + timedelta(seconds=120)
            assert data.cache_hit is hit and data.cache_age_s == age
            assert data.price_status == data.stock_status == "fresh"
        assert result.cheapest == result.cheapest_comparable == result.offers[0]
        assert result.cheapest.product_id == "101"


@pytest.mark.req("R-OFFER-FRESHNESS.cache", "R-OFFER-FRESHNESS.observation")
async def test_wb_pagination_reads_are_not_offer_receipts(wb_v9):
    pages, clock = wb_v9
    await wb.wb_search("Kettle")
    clock.elapsed = 17
    with offer_context.observe_offers() as reads:
        second = await wb.wb_search("Kettle", page=2)
        receipt = reads.observation
        await wb.wb_search("Kettle", page=1)  # A genuine cache hit alongside a different load.
    assert [item.nm_id for item in second.items] == [201, 202, 203]
    assert receipt.cache_hit is False and receipt.fetched_at == START + timedelta(seconds=17)
    assert reads.observation.cache_hit is None and reads.observation.fetched_at is None

    with offer_context.observe_offers() as wrapped:
        repeat = await wb.wb_search("Kettle", page=3)
    assert repeat.status == "no_results" and wrapped.observation is None
    assert pages == [1, 2, 3]


@pytest.mark.req("R-OFFER-FRESHNESS.cache", "R-OFFER-FRESHNESS.observation", "R-OFFER-FRESHNESS.policy")
async def test_wb_fingerprint_alone_cannot_make_an_unvalidated_quote_fresh(wb_v9, wb_stock):
    pages, _ = wb_v9
    wb_stock.clear()  # Missing quantities warn and prevent admission of this payload.
    result = await server.compare_prices(
        "Kettle", sources=["wildberries"], options={"freshness": {"require_fresh": True, "max_age_s": 300}}
    )

    assert pages == [1] and len(result.offers) == 3
    for row in result.offers:
        assert row.price_rub is not None and row.in_stock is None
        assert row.freshness.fetched_at is None and row.freshness.cache_hit is None
        assert row.freshness.price_status == "unknown"
    assert result.cheapest is result.cheapest_comparable is None
