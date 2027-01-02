"""Ozon web calls through the real composer cache, with synthetic transport replies."""
# START_MODULE_CONTRACT
# PURPOSE: Reject unhealthy cards and review batches, preserve page expiry and report the first review tier.
# SCOPE: Public calls; in-memory cache with a controlled clock; HTTP and CDP fakes below the cache.
# DEPENDS: pytest; unittest.mock; mcp_core.cache,offer_context; ozon_connector.server.
# LINKS: M-OZON; R-CACHE-VALIDATED.recovery; R-CACHE-AND-FAULT-ISOLATION.cache; R-OFFER-FRESHNESS.cache;
#        R-OZON-CUSTOMS-DUTY.card; R-OZON-REVIEW-ITEM-ID; R-GUIDE-CONTRACTS.
# KEYWORDS: customs payment, lost SKU, stale attribution, partial pagination.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# tiers: Supply both transport seams without a browser, network, credentials or a real clock.
# test_*: Observe recovery, per-page expiry, rejected refresh and mixed-tier pagination via public tools.
# END_MODULE_MAP

import json
from unittest.mock import AsyncMock

import pytest
from mcp_core.cache import TTLCache
from mcp_core.offer_context import observe_offers
from ozon_connector import server


@pytest.fixture
def tiers(monkeypatch):
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.delenv("OZON_OPEN_CARD_SKU", raising=False)
    monkeypatch.setattr(server, "_proxy", lambda: None)
    monkeypatch.setattr(server, "_polite_wait", AsyncMock())
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120, clock=lambda: 0.0))
    http, cdp = AsyncMock(), AsyncMock()
    monkeypatch.setattr(server, "_run_sync_bounded", http)
    monkeypatch.setattr(server, "_cdp_fetch_json", cdp)
    return http, cdp


def _card(duty: str | None = None) -> str:
    states = {"webPrice-1": {"isAvailable": True, "price": "68 070 ₽"}}
    if duty is not None:
        states["webIconWithText-1"] = {"params": {"mode": "customsDuty"}, "textRs": [{"content": duty}]}
    return json.dumps({"widgetStates": states})


def _reviews(*ids, score=4.7, more=False) -> str:
    rows = [{"itemId": sku, "content": {"comment": "Good", "score": 5}} for sku in ids]
    paging = {"nextButton": "?page=2&page_key=abc&sort=usefulness_desc"} if more else {}
    states = {"webListReviews-1": {"reviews": rows, "paging": paging}, "webReviewProductScore-1": {"totalScore": score}}
    return json.dumps({"widgetStates": states})


@pytest.mark.req("R-CACHE-VALIDATED.recovery", "R-CACHE-AND-FAULT-ISOLATION.cache", "R-OZON-CUSTOMS-DUTY.card")
@pytest.mark.parametrize("tier", ["curl_cffi", "cdp"])
async def test_customs_warnings_do_not_hide_a_repaired_card(tiers, tier):
    http, cdp = tiers
    http.return_value = (403, "denied")
    transport = http if tier == "curl_cffi" else cdp
    transport.side_effect = [(200, _card("уточняется")), (200, _card("~8 167 ₽")), (200, _card())]

    unreadable = await server.ozon_card("123")
    assert unreadable.meta.healthy is False and unreadable.customs_duty_rub is None
    assert any(w.startswith("customs_duty:") for w in unreadable.meta.warnings)
    numeric = await server.ozon_card("123")
    assert (numeric.tier_used, numeric.customs_duty_rub, numeric.price) == (tier, 8167.0, 68070.0)
    assert numeric.meta.healthy is False
    domestic = await server.ozon_card("123")
    assert domestic.tier_used == tier and domestic.meta.healthy is True
    repeat = await server.ozon_card("123")
    assert (repeat.tier_used, repeat.customs_duty_rub, repeat.price) == ("cache", None, 68070.0)
    assert (http.await_count, cdp.await_count) == (3, 3 if tier == "cdp" else 0)


@pytest.mark.req("R-CACHE-VALIDATED.recovery", "R-OZON-REVIEW-ITEM-ID")
@pytest.mark.parametrize("tier", ["curl_cffi", "cdp"])
@pytest.mark.parametrize(
    ("bad", "warning"),
    [(_reviews("bad", {}), "review_item_id_missing:"), (_reviews(123, score=9), "score_out_of_range:")],
    ids=["lost-item-ids", "invalid-score"],
)
async def test_unhealthy_reviews_do_not_hide_repaired_attribution(tiers, tier, bad, warning):
    http, cdp = tiers
    http.return_value = (403, "denied")
    transport = http if tier == "curl_cffi" else cdp
    transport.side_effect = [(200, bad), (200, _reviews(123, "unknown"))]

    rejected = await server.ozon_reviews("123")
    assert rejected.meta.healthy is False and any(w.startswith(warning) for w in rejected.meta.warnings)
    repaired = await server.ozon_reviews("123")
    assert (repaired.tier_used, repaired.meta.healthy, repaired.own_reviews) == (tier, True, 1)
    assert any(w.startswith("info:review_item_id_missing:") for w in repaired.meta.warnings)
    repeat = await server.ozon_reviews("123")
    assert (repeat.tier_used, repeat.reviews) == ("cache", repaired.reviews)
    assert (http.await_count, cdp.await_count) == (2, 2 if tier == "cdp" else 0)


@pytest.mark.req("R-OFFER-FRESHNESS.cache", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize(
    ("tool", "good", "bad"),
    [(server.ozon_card, _card(), _card("~8 167 ₽")), (server.ozon_reviews, _reviews(123), _reviews("bad"))],
    ids=["card", "reviews"],
)
async def test_unhealthy_refresh_keeps_the_last_good_entry(tiers, tool, good, bad):
    http, cdp = tiers
    http.side_effect = [(200, good), (200, bad)]
    initial = await tool("123")
    assert initial.meta.healthy is True
    with observe_offers(refresh=True):
        rejected = await tool("123")
        assert rejected.tier_used == "curl_cffi" and rejected.meta.healthy is False
    retained = await tool("123")
    assert retained.tier_used == "cache"
    assert retained.model_dump(exclude={"tier_used"}) == initial.model_dump(exclude={"tier_used"})
    assert (http.await_count, cdp.await_count) == (2, 0)


@pytest.mark.req("R-OFFER-FRESHNESS.cache", "R-CACHE-VALIDATED.recovery", "R-GUIDE-CONTRACTS")
async def test_failed_page_two_refresh_does_not_mix_review_batches(tiers):
    http, cdp = tiers
    http.side_effect = [
        (200, _reviews(123, more=True)),
        (200, _reviews(456)),
        (200, _reviews(789, more=True)),
        (403, "denied"),
    ]
    cdp.return_value = (500, "unavailable")
    initial = await server.ozon_reviews("123", limit=2)
    assert [r.item_id for r in initial.reviews] == [123, 456]
    with observe_offers(refresh=True):
        incomplete = await server.ozon_reviews("123", limit=2)
        assert incomplete.partial and incomplete.meta.healthy and incomplete.reviews[0].item_id == 789
    retained = await server.ozon_reviews("123", limit=2)
    assert [r.item_id for r in retained.reviews] == [123, 456]
    assert (http.await_count, cdp.await_count) == (4, 1)


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache", "R-OFFER-FRESHNESS.cache")
@pytest.mark.parametrize("first_tier", ["cache", "curl_cffi"])
async def test_review_pages_expire_from_receipt_not_batch_completion(tiers, monkeypatch, first_tier):
    http, cdp = tiers
    now = 0.0
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=10, clock=lambda: now))

    def fetch(*args, **kwargs):
        nonlocal now
        if http.await_count == 1:
            return 200, _reviews(123, more=True)
        if http.await_count == 2:
            now = 11.0  # Page one expires while page two is in flight.
            return 200, _reviews(456)
        return 200, _reviews(789, more=True)

    http.side_effect = fetch
    if first_tier == "cache":
        initial = await server.ozon_reviews("123", limit=1)
        assert (initial.tier_used, initial.reviews[0].item_id) == ("curl_cffi", 123)
        now = 9.0

    batch = await server.ozon_reviews("123", limit=2)
    assert batch.tier_used == first_tier and batch.meta.healthy and not batch.partial
    assert [r.item_id for r in batch.reviews] == [123, 456]

    now = 12.0
    refreshed = await server.ozon_reviews("123", limit=1)
    assert (refreshed.tier_used, refreshed.reviews[0].item_id) == ("curl_cffi", 789)
    repeat = await server.ozon_reviews("123", limit=2)
    assert [r.item_id for r in repeat.reviews] == [789, 456]
    assert (http.await_count, cdp.await_count) == (3, 0)


@pytest.mark.req("R-GUIDE-CONTRACTS")
@pytest.mark.parametrize("first_tier", ["curl_cffi", "cache"])
@pytest.mark.parametrize("status", [200, 500])
async def test_reviews_report_first_page_tier_when_later_tier_changes(tiers, first_tier, status):
    http, cdp = tiers
    http.side_effect = [(200, _reviews(123, more=True)), (403, "denied")]
    cdp.return_value = (status, _reviews(456) if status == 200 else "unavailable")
    if first_tier == "cache":
        first = await server.ozon_reviews("123", limit=1)
        assert (first.tier_used, first.returned, first.partial) == ("curl_cffi", 1, False)

    result = await server.ozon_reviews("123", limit=2)
    assert result.meta.healthy is True and result.own_reviews == 1
    assert (http.await_count, cdp.await_count) == (2, 1)
    if status == 500:
        assert result.partial and result.stop_reason == "http" and result.returned == 1
        assert result.last_error["tier"] == "cdp" and result.last_error["code"] == 500
    else:
        assert not result.partial and result.last_error is None and result.returned == 2
    assert result.tier_used == first_tier
