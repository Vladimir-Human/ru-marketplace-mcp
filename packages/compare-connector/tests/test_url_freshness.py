"""URL savings require trustworthy prices on both sides when freshness is requested."""

# START_MODULE_CONTRACT
# PURPOSE: Preserve legacy URL calls and refuse stale, mismatched or unconfirmed price comparisons.
# SCOPE: Typed offer cases and controlled card/comparison functions. No network, credentials or browser.
# DEPENDS: pytest; compare_connector.url_compare,freshness,models_output; mcp_core.cache,errors.
# LINKS: M-URL-COMPARE; R-COMPARE-FROM-URL.canonical-and-compare; R-OFFER-FRESHNESS.policy; R-NO-FABRICATION.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Old keyword shape, option propagation, re-read bounds and source/alternative freshness guards.
# END_MODULE_MAP

from datetime import UTC, datetime, timedelta

import pytest
from compare_connector.freshness import FreshnessPolicy
from compare_connector.models_output import CompareResponse, MarketOffer, OfferFreshness
from compare_connector.url_compare import compare_from_url
from mcp_core.cache import TTLCache
from mcp_core.errors import BadRequestError

URL = "https://www.ozon.ru/product/milk-12345/"


def _offer(price: int, *, age: int = 0, verified: bool = False, source: str = "lenta") -> MarketOffer:
    received = datetime.now(UTC) - timedelta(seconds=age)
    return MarketOffer(
        source=source,
        product_id=str(price),
        title="milk",
        price_rub=price,
        in_stock=True,
        freshness=OfferFreshness(
            data_origin="product_card" if verified else "search_result",
            fetched_at=received,
            verification_status="card_verified" if verified else "search_only",
            verified_at=received if verified else None,
            price_verified=verified,
            stock_verified=verified,
            card_in_stock=True if verified else None,
        ),
    )


@pytest.mark.req("R-OFFER-FRESHNESS.compatibility", "R-COMPARE-FROM-URL.canonical-and-compare")
async def test_legacy_comparer_needs_no_new_keywords_or_clocks() -> None:
    async def card(source, url):
        return {"title": "milk", "price": 120}, ""

    async def legacy(*, query, per_source_limit, sources, in_stock_only, eur_rub_rate):
        return CompareResponse(query=query, offers=[MarketOffer(source="lenta", price_rub=90, title=query)])

    response = await compare_from_url(URL, options=None, policy=None, card_fetcher=card, price_comparer=legacy)
    assert response.best_alternative.price_rub == 90 and response.savings_rub == 30
    assert response.savings_pct == 25 and not response.warnings


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-GROCERY-LOCATION.privacy", "R-COMPARE-FROM-URL.canonical-and-compare")
async def test_options_propagate_once_and_only_eligible_other_stores_can_save_money() -> None:
    cache = TTLCache(ttl_s=30)
    options = {"location": {"stores": {"lenta": "124"}}, "freshness": {"require_fresh": True}, "checkout": {}}
    calls = []
    rows = [_offer(40, source="ozon"), _offer(50, age=1200), MarketOffer(source="metro", price_rub=55), _offer(90)]

    async def card(source, url):
        async def load():
            return {"title": "milk", "price": 120, "is_available": True}

        return await cache.get_or_fetch("card", load), ""

    async def compare(**kwargs):
        calls.append(kwargs)
        return CompareResponse(query=kwargs["query"], offers=rows, total_offers=len(rows))

    output = await compare_from_url(URL, options=options, card_fetcher=card, price_comparer=compare)
    assert len(calls) == 1 and calls[0]["options"] == options and "policy" not in calls[0]
    assert output.best_alternative.price_rub == 90 and output.savings_rub == 30
    assert [o.price_rub for o in output.cheaper_comparable_offers] == [90]
    assert len(output.comparison.offers) == 4 and output.source_price_rub == 120
    assert all("124" not in text for text in output.warnings)


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-NO-FABRICATION", "R-COMPARE-FROM-URL.canonical-and-compare")
@pytest.mark.parametrize(
    "evidence",
    [
        {"meta": {"cached": True}},
        {"_meta": {"healthy": False, "cached": False}},
        {"meta": {"cached": False}, "source_observed_at": "2000-01-01T00:00:00Z"},
        {"meta": {"cached": False}, "price_observed_at": "2000-01-01T00:00:00Z"},
        {"meta": {"cached": False}, "offer_expires_at": "2000-01-01T00:00:00Z"},
        {"meta": {"cached": False}, "price_observed_at": "not a timestamp"},
        {"observed_at": "2000-01-01T00:00:00Z"},  # No app receipt or explicit source clock.
    ],
)
async def test_unconfirmed_source_amount_stays_visible_but_not_a_savings_baseline(evidence) -> None:
    async def card(source, url):
        return {"title": "milk", "price": 120, **evidence}, ""

    async def compare(**kwargs):
        return CompareResponse(query=kwargs["query"], offers=[_offer(90)])

    response = await compare_from_url(
        URL, options={"freshness": {"require_fresh": True}}, card_fetcher=card, price_comparer=compare
    )
    assert response.source_price_rub == 120 and response.best_alternative.price_rub == 90
    assert response.savings_rub is response.savings_pct is None and not response.cheaper_comparable_offers
    assert any("source_freshness:" in w for w in response.warnings)


@pytest.mark.req(
    "R-OFFER-FRESHNESS.cache", "R-OFFER-FRESHNESS.verification", "R-COMPARE-FROM-URL.canonical-and-compare"
)
async def test_verification_refreshes_the_source_once_and_does_not_recheck_the_nested_results() -> None:
    cache = TTLCache(ttl_s=60)
    cache.set("card", {"title": "milk", "price": 300})
    loads, calls = [], []
    policy = FreshnessPolicy(verify_before_recommendation=True)

    async def card(source, url):
        async def live_card():
            loads.append(source)
            return {"title": "milk", "price": 120, "is_available": True}

        return await cache.get_or_fetch("card", live_card), ""

    async def compare(**kwargs):
        calls.append(kwargs)
        return CompareResponse(
            query=kwargs["query"], offers=[_offer(70), _offer(80, age=1200, verified=True), _offer(90, verified=True)]
        )

    response = await compare_from_url(
        URL,
        options={"freshness": {"verify_before_recommendation": True}},
        policy=policy,
        in_stock_only=True,
        card_fetcher=card,
        price_comparer=compare,
    )
    assert loads == ["ozon"] and len(calls) == 1
    assert response.source_price_rub == 120 and response.best_alternative.price_rub == 90
    assert response.savings_rub == 30 and response.savings_pct == 25
    assert [o.price_rub for o in response.cheaper_comparable_offers] == [90]


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-FROM-URL.canonical-and-compare")
async def test_another_wb_card_is_never_a_verified_source_quote() -> None:
    async def card(source, url):
        return {"items": [{"nm_id": 999, "name": "milk", "price_rub": 120}], "meta": {"cached": False}}, "123"

    async def compare(**kwargs):
        return CompareResponse(query=kwargs["query"], offers=[_offer(90, verified=True)])

    response = await compare_from_url(
        "https://www.wildberries.ru/catalog/123/detail.aspx",
        options={"freshness": {"verify_before_recommendation": True}},
        card_fetcher=card,
        price_comparer=compare,
    )
    assert response.savings_rub is response.savings_pct is None and not response.cheaper_comparable_offers
    assert any("source_freshness:" in w for w in response.warnings)


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-FROM-URL.host-guard")
async def test_invalid_freshness_options_stop_before_any_read() -> None:
    calls = []

    async def unexpected(source, url):
        calls.append(source)
        return {}, ""

    with pytest.raises(BadRequestError, match="freshness"):
        await compare_from_url(URL, options={"freshness": {"verify_top_n": 99}}, card_fetcher=unexpected)
    assert calls == []


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-COMPARABLE-OUTLIER")
async def test_url_reselection_does_not_restore_a_previously_excluded_outlier() -> None:
    async def card(source, url):
        return {"title": "milk", "price": 120, "meta": {"cached": False}}, ""

    async def compare(**kwargs):
        rows = [_offer(1), _offer(95, age=900), _offer(100), _offer(110, age=900)]
        return CompareResponse(query=kwargs["query"], offers=rows, total_offers=4, cheapest_comparable=rows[2])

    result = await compare_from_url(
        URL, policy=FreshnessPolicy(require_fresh=True), card_fetcher=card, price_comparer=compare
    )
    assert result.best_alternative.price_rub == 100 and result.savings_rub == 20
    assert [row.price_rub for row in result.cheaper_comparable_offers] == [100]


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-INTERFACE-GUARDS.output-size")
async def test_an_independently_returned_qualified_winner_survives_nested_offer_trimming() -> None:
    async def card(source, url):
        return {"title": "milk", "price": 120, "meta": {"cached": False}}, ""

    async def compare(**kwargs):
        winner = _offer(110, verified=True)
        return CompareResponse(
            query=kwargs["query"],
            total_offers=2,
            offers=[_offer(95, age=900)],
            cheapest=winner,
            cheapest_comparable=winner,
        )

    result = await compare_from_url(
        URL, policy=FreshnessPolicy(require_fresh=True), card_fetcher=card, price_comparer=compare
    )
    assert result.best_alternative.price_rub == 110 and result.savings_rub == 10
    assert len(result.comparison.offers) == 1 and result.comparison.offers[0].price_rub == 95


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-NO-FABRICATION")
async def test_unknown_alternative_age_cannot_support_a_numeric_savings_claim() -> None:
    async def card(source, url):
        return {"title": "milk", "price": 120, "meta": {"cached": False}}, ""

    async def compare(**kwargs):
        unknown = MarketOffer(source="lenta", product_id="90", title="milk", price_rub=90)
        return CompareResponse(query=kwargs["query"], offers=[unknown])

    result = await compare_from_url(
        URL, policy=FreshnessPolicy(max_age_s=60), card_fetcher=card, price_comparer=compare
    )
    assert result.savings_rub is result.savings_pct is None and not result.cheaper_comparable_offers
    assert any(note.startswith("alternative_freshness:") for note in result.warnings)


@pytest.mark.req("R-OFFER-FRESHNESS.observation", "R-NO-FABRICATION")
@pytest.mark.parametrize("extra", [{"status": "error"}, {"source_observed_at": "2000-01-01T00:00:00Z"}])
async def test_explicit_envelope_error_or_old_clock_is_not_lost_when_unwrapping_a_card(extra) -> None:
    async def card(source, url):
        return {"items": [{"nm_id": 123, "name": "milk", "price_rub": 120}], "meta": {"cached": False}, **extra}, "123"

    async def compare(**kwargs):
        return CompareResponse(query=kwargs["query"], offers=[_offer(90)])

    response = await compare_from_url(
        "https://www.wildberries.ru/catalog/123/detail.aspx",
        policy=FreshnessPolicy(require_fresh=True),
        card_fetcher=card,
        price_comparer=compare,
    )
    assert response.savings_rub is None and response.savings_pct is None
    assert any(note.startswith("source_freshness:") for note in response.warnings)
