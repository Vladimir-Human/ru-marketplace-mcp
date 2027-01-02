"""Conditional cash evidence and winner gates across search, deals and checkout.

START_MODULE_CONTRACT
PURPOSE: Do not split one qualified badge into two cheaper, independent prices or restore a stale winner.
SCOPE: Pinned search captures with one mutated label or role, and deterministic domain clocks. No online reads.
DEPENDS: compare_connector checkout, offer_flow, shopping, deal_adapters; Globus and Lenta parsers; pytest.
LINKS: R-GLOBUS-CONNECTOR.prices; R-LENTA-CONNECTOR.prices; R-COMPARE-GROCERY-DEALS.roles;
       R-GROCERY-PRICING.offer; R-COMPARE-CHECKOUT.shelf; R-COMPARE-CHECKOUT.basket; R-OFFER-FRESHNESS.policy.
END_MODULE_CONTRACT
START_MODULE_MAP
  _globus / _lenta: Mutate only native facts in existing fixture records.
  _retained: Pass the typed evidence through the real comparison and discovery projections.
  test_*: Combined qualifications, ambiguous roles and optional age filters before winner selection.
END_MODULE_MAP
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from compare_connector import shopping
from compare_connector.basket import aggregate_basket
from compare_connector.checkout import personalized_shelf, plan_checkout
from compare_connector.checkout_context import CheckoutRequest
from compare_connector.deal_adapters import native_terms
from compare_connector.delivery_options import DeliveryOptions, DeliveryRate
from compare_connector.freshness import FreshnessPolicy, assess_freshness
from compare_connector.grocery_pricing import price_offer
from compare_connector.models_output import CompareResponse, MarketOffer, OfferFreshness, SaleTerms
from compare_connector.offer_flow import eligible_offer
from compare_connector.promotion_rules import ShopperProfile
from globus_connector import parser as globus
from lenta_connector import parser as lenta
from lenta_connector.models_output import LentaProduct

PACKAGES = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)


def _globus(label: str, *, bulk: bool = False):
    text = (PACKAGES / "globus-connector/tests/fixtures/search_milk_live.html").read_text(encoding="utf-8")
    queries = globus.extract_next_data(text)["props"]["pageProps"]["dehydratedState"]["queries"]
    listing = next(q for q in queries if q["queryKey"][0] == "catalog-search-result")
    row = listing["state"]["data"]["pages"][0]["data"]["products"]["items"][2 if bulk else 1]
    badge = next(b for b in row["badges"] if b["type"] == 4)
    if not bulk:
        assert badge["additional_text"] == "по карте" and row["price"] == 17699
        badge["display_text"] = "176,99 ₽"  # show the captured card amount instead of the percentage
    badge["additional_text"] = label
    item, _ = globus._parse_search_item(row)
    return item


def _lenta(**flags):
    data = (PACKAGES / "lenta-connector/tests/fixtures/search_milk.json").read_text(encoding="utf-8")
    raw = json.loads(data)
    raw["items"][0]["prices"].update(flags)
    return LentaProduct.model_validate(lenta.parse_search(raw)["items"][0])


def _retained(source, row):
    # Same adapter seam as a native search result, without substituting any price policy.
    offer = MarketOffer(
        source=source,
        product_id=row.product_id,
        title=row.title,
        price_rub=row.price_rub,
        in_stock=row.in_stock,
        store_key="5011" if source == "globus" else str(row.store_id),
        sale_terms=SaleTerms(available=row.stock_max if source == "globus" else row.quantity),
    )
    with shopping.scenario({"checkout": {"profile": {}}}):
        shopping.retain_terms(offer, row)
    return offer


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-GROCERY-PRICING.offer", "R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES")
@pytest.mark.parametrize("label", ["от 3 шт по карте", "По карте от 3х шт."])
def test_one_globus_badge_needs_both_qualifications_and_yields_one_application(label):
    row = _globus(label)
    offer = _retained("globus", row)
    member = ShopperProfile(loyalty_programs=["globus_card"])
    no_card = ShopperProfile(loyalty_programs=[])
    assert offer.price_rub == offer.price_native == 196.99
    assert price_offer(offer, profile=no_card, quantity=3).total_rub == 590.97
    assert price_offer(offer, profile=member, quantity=1).total_rub == 196.99
    assert price_offer(offer, profile=ShopperProfile(), quantity=3).total_rub == 590.97
    qualified = price_offer(offer, profile=member, quantity=3)
    assert qualified.total_rub == 530.97 and qualified.savings_rub == 60
    (applied,) = qualified.applications
    assert applied.applied and applied.required_quantity == 3 and "loyalty:globus_card" in applied.met_conditions
    (deal,) = native_terms("globus", row)
    assert deal.min_quantity == 3 and deal.quantity_unit == "pcs" and deal.loyalty_program == "globus"
    assert deal.conditional_price_rub == 176.99 and deal.stackable is None
    assert "promotion_scope" not in row.model_dump()


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-GROCERY-PRICING.offer", "R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES")
def test_globus_loyalty_on_a_separate_tier_does_not_erase_a_proven_regular_price():
    public = ShopperProfile(loyalty_programs=[])
    plain = _retained("globus", _globus("от 5ти шт", bulk=True))
    assert price_offer(plain, profile=public, quantity=5).total_rub == 824.95
    row = _globus("от 5ти шт по карте", bulk=True)
    combined = _retained("globus", row)
    assert combined.price_rub == 193.99
    assert price_offer(combined, profile=public, quantity=5).total_rub == 969.95
    member = ShopperProfile(loyalty_programs=["globus_card"])
    assert price_offer(combined, profile=member, quantity=5).total_rub == 824.95
    assert price_offer(combined, profile=member, quantity=4).total_rub == 775.96
    (deal,) = native_terms("globus", row)
    assert deal.min_quantity == 5 and deal.loyalty_program == "globus"


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-GROCERY-PRICING.offer", "R-COMPARE-GROCERY-DEALS.roles")
@pytest.mark.parametrize(
    "label", ["от 3 шт по карте с купоном", "по карте от 3 шт до 5 шт", "по карте при заказе от 900 ₽"]
)
def test_unmodeled_qualifiers_are_not_discarded_even_for_members(label):
    row = _globus(label)
    offer = _retained("globus", row)
    result = price_offer(offer, profile=ShopperProfile(loyalty_programs=["globus_card"]), quantity=3)
    assert result.total_rub == 590.97 and result.savings_rub is None
    assert all(not app.applied for app in result.applications)
    assert all(term.promotion_type == "unknown" for term in native_terms("globus", row))


@pytest.mark.req("R-LENTA-CONNECTOR.prices", "R-GROCERY-PRICING.offer", "R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES")
@pytest.mark.parametrize("loyalty,subscription", [(False, True), (True, True), (True, None), (True, "false")])
def test_lenta_card_cannot_unlock_a_subscription_or_uncertain_role(loyalty, subscription):
    buyer = ShopperProfile(loyalty_programs=["lenta_card"], subscriptions=[])
    ordinary = _lenta()
    assert price_offer(_retained("lenta", ordinary), profile=buyer).total_rub == 229.99
    row = _lenta(isLoyaltyCardPrice=loyalty, isSubscriptionPrice=subscription)
    offer = _retained("lenta", row)
    result = price_offer(offer, profile=buyer)
    assert offer.price_rub == result.total_rub == 284.29 and result.savings_rub is None
    (condition,) = result.applications
    assert condition.eligibility == "unknown" and not condition.applied
    (deal,) = native_terms("lenta", row)
    assert deal.promotion_type == "unknown" and deal.loyalty_program is None
    assert (
        "promotion_scope" not in row.model_dump()
        and "promotion_scope" not in row.model_json_schema(mode="serialization")["properties"]
    )


@pytest.mark.req("R-LENTA-CONNECTOR.prices", "R-GROCERY-PRICING.offer")
def test_lenta_serialized_price_with_lost_prerequisites_is_not_proof_of_an_unconditional_card_rate():
    row = _lenta(isLoyaltyCardPrice=False, isSubscriptionPrice=True)
    replayed = LentaProduct.model_validate(row.model_dump())
    buyer = ShopperProfile(loyalty_programs=["lenta_card"])
    assert price_offer(_retained("lenta", replayed), profile=buyer).total_rub == 284.29


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-CHECKOUT.shelf", "R-COMPARE-CHECKOUT.basket")
@pytest.mark.parametrize("maximum", [0, 60])
def test_explicit_max_age_cannot_resurrect_stale_offers_for_buyer_or_checkout(maximum):
    policy = FreshnessPolicy(max_age_s=maximum)
    old = _retained("globus", _globus("по карте"))
    alternative = MarketOffer(
        source="globus", product_id="new", price_rub=200, store_key="5011", in_stock=True, title="молоко"
    )
    tea = MarketOffer(source="globus", product_id="tea", price_rub=50, store_key="5011", in_stock=True, title="чай")
    for row, age in [(old, maximum + 1), (alternative, maximum), (tea, 0)]:
        row.freshness = OfferFreshness(fetched_at=NOW - timedelta(seconds=age))
        row.freshness = assess_freshness(row, policy, now=NOW)
    assert not eligible_offer(old, policy, in_stock_only=True) and eligible_offer(
        alternative, policy, in_stock_only=True
    )
    rows = [
        CompareResponse(query="молоко", offers=[old, alternative], cheapest_comparable=alternative, complete=True),
        CompareResponse(query="чай", offers=[tea], cheapest_comparable=tea, complete=True),
    ]
    profile = ShopperProfile(loyalty_programs=["globus_card"])
    report = personalized_shelf(rows[0], profile=profile, freshness=policy, in_stock_only=True)
    assert report.standard_price_rub == report.personalized_price_rub == 200
    assert [o.product_id for o in report.offers] == ["new"] and "freshness_excluded" in report.gaps
    request = CheckoutRequest(
        profile=profile, delivery=DeliveryOptions(rates=[DeliveryRate(source="globus", store_key="5011", fee_rub=0)])
    )
    basket = aggregate_basket(["молоко", "чай"], rows, sources_queried=["globus"])
    result = plan_checkout(basket, rows, request=request, freshness=policy, in_stock_only=True)
    assert result.total_rub == result.personalized_goods_rub == 250
    assert result.selected[0].lines[0].product_id == "new" and result.delivery.recommendation is None
    assert old in rows[0].offers and old.price_rub == 196.99


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-CHECKOUT.delivery")
def test_stale_only_evidence_is_not_a_selected_or_discounted_order():
    rows = [
        CompareResponse(
            query=q,
            complete=True,
            offers=[
                MarketOffer(
                    source="globus",
                    product_id=str(i),
                    price_rub=100,
                    store_key="5011",
                    title=q,
                    in_stock=True,
                    freshness=OfferFreshness(status="stale", price_status="stale", stock_status="stale"),
                )
            ],
        )
        for i, q in enumerate(("молоко", "чай"))
    ]
    basket = aggregate_basket([r.query for r in rows], rows, sources_queried=["globus"])
    request = CheckoutRequest(
        profile=ShopperProfile(),
        delivery=DeliveryOptions(rates=[DeliveryRate(source="globus", store_key="5011", fee_rub=0)]),
    )
    report = plan_checkout(basket, rows, request=request, freshness=FreshnessPolicy(max_age_s=0))
    assert not report.selected and not report.delivery.plans and report.delivery.recommendation is None
    assert not report.complete and report.net_savings_rub is None and report.personalized_goods_rub is None


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-GROCERY-PRICING.offer", "R-COMPARE-GROCERY-DEALS.roles")
def test_revalidated_globus_tier_cannot_lose_its_compulsory_card():
    row = _globus("от 5ти шт по карте", bulk=True)
    public = type(row).model_validate(row.model_dump())
    buyer = ShopperProfile(loyalty_programs=[])
    quote = price_offer(_retained("globus", public), profile=buyer, quantity=5)
    assert quote.total_rub == 969.95 and not any(a.applied for a in quote.applications)
    assert all(t.promotion_type == "unknown" for t in native_terms("globus", public))


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-GROCERY-PRICING.offer", "R-NO-FABRICATION")
def test_separate_card_qualifier_in_comments_cannot_turn_a_tier_into_an_open_price():
    html = (PACKAGES / "globus-connector/tests/fixtures/search_milk_live.html").read_text(encoding="utf-8")
    data = globus.extract_next_data(html)
    q = next(
        q
        for q in data["props"]["pageProps"]["dehydratedState"]["queries"]
        if q["queryKey"][0] == "catalog-search-result"
    )
    raw = q["state"]["data"]["pages"][0]["data"]["products"]["items"][1]
    raw["price_representation"]["comments"] = ["без карты", "от 3 шт по карте"]
    item, _ = globus._parse_search_item(raw)
    member = ShopperProfile(loyalty_programs=["globus_card"])
    price = price_offer(_retained("globus", item), profile=member)
    assert price.total_rub == 196.99 and not any(a.applied for a in price.applications)
