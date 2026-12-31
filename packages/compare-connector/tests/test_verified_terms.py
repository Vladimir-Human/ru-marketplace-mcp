"""A fresh everyday amount cannot carry an old order limit or an unrelated tier through verification.

START_MODULE_CONTRACT
PURPOSE: Drive the real verify callback, availability policy, quantity quoting and promotion selection.
SCOPE: Offline captured search rows and typed card controls; replace only the native card dispatch.
DEPENDS: compare_connector verification and checkout; Globus and Metro parsers, Pydantic models, pytest.
LINKS: R-OFFER-FRESHNESS.verification; R-COMPARE-CHECKOUT.basket; R-COMPARE-BASKET.lines;
       R-COMPARE-BASKET.store; R-GROCERY-PRICING.offer; R-NO-FABRICATION; R-FIXTURES.
END_MODULE_CONTRACT
START_MODULE_MAP
  _check: Return one source-native card for the listing without contacting a shop.
  test_*: Stock bounds, independent tier checks, unconfirmed terms and exact channel/quantity matches.
END_MODULE_MAP
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from compare_connector import server, shopping
from compare_connector.adapters_grocery import _sale_terms
from compare_connector.basket import aggregate_basket
from compare_connector.basket_lines import BasketLine, BasketPlan, quote_line
from compare_connector.checkout import plan_checkout
from compare_connector.checkout_context import CheckoutRequest
from compare_connector.delivery_options import DeliveryOptions, DeliveryRate
from compare_connector.freshness import FreshnessPolicy, apply_freshness_policy
from compare_connector.grocery_pricing import price_offer
from compare_connector.models_output import CompareResponse, MarketOffer
from compare_connector.offer_flow import eligible_offer
from compare_connector.promotion_rules import ShopperProfile
from globus_connector.models_output import GlobusCardResponse
from globus_connector.parser import parse_card_html, parse_search_html
from metro_connector.models_output import MetroCardResponse
from metro_connector.parser import parse_search_payload

PACKAGES = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 14, 10, tzinfo=UTC)
POLICY = FreshnessPolicy(verify_before_recommendation=True, require_fresh=True)


def _globus(index=2):
    text = (PACKAGES / "globus-connector/tests/fixtures/search_milk_live.html").read_text(encoding="utf-8")
    items, _, _, store, _ = parse_search_html(text)
    row = items[index]
    offer = MarketOffer(
        source="globus",
        product_id=row.product_id,
        title=row.title,
        store_key=str(store),
        price_rub=row.price_rub,
        in_stock=row.in_stock,
        sale_terms=_sale_terms(row, "globus"),
    )
    with shopping.scenario({"checkout": {"profile": {}}}):
        shopping.retain_terms(offer, row)
    # Typed counterfactual card of the selected search item: only individual card facts change below.
    card = GlobusCardResponse.model_validate(
        {**row.model_dump(), "store_id": store, "promotion_scope": row.promotion_scope}
    )
    return offer, card


async def _check(monkeypatch, offer, card):
    calls = []

    async def card_answer(source, target):
        calls.append((source, target))
        # The native host observes role evidence before serializing the card into the public envelope.
        shopping.observe_card_terms(source, card)
        return card.model_dump(mode="json", by_alias=False), ""

    monkeypatch.setattr(server, "_call_card_tool", card_answer)
    checked = await apply_freshness_policy([offer], POLICY, verify_offer=server.compare_verify_offer, now=NOW)
    assert calls == [(offer.source, offer.product_id)]
    return checked[0]


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-BASKET.lines", "R-COMPARE-CHECKOUT.basket", "R-FIXTURES")
async def test_card_limit_takes_precedence_in_quantity_and_delivery_checks(monkeypatch):
    offer, card = _globus()
    assert offer.sale_terms.available == 18 and card.wholesale_min_qty == 5
    before = offer.model_copy(deep=True)
    card.stock_max = 1
    verified = await _check(monkeypatch, offer, card)
    assert verified.freshness.price_verified and verified.freshness.stock_verified
    assert verified.sale_terms.available == 1 and verified.price_rub == offer.price_rub
    assert offer == before
    cart = BasketPlan(
        items=[
            BasketLine(query="молоко", quantity=5, unit="package"),
            BasketLine(query="авида", quantity=1, unit="package"),
        ]
    )
    assert quote_line(cart.items[0], verified, use_online_tiers=False) is None
    second, second_card = _globus(0)
    control = await _check(monkeypatch, second, second_card)
    replies = [
        CompareResponse(query="молоко", complete=True, offers=[verified]),
        CompareResponse(query="авида", complete=True, offers=[control]),
    ]
    basket = aggregate_basket(
        [line.query for line in cart.items], replies, sources_queried=["globus"], plan=cart, in_stock_only=True
    )
    request = CheckoutRequest(
        profile=ShopperProfile(),
        delivery=DeliveryOptions(rates=[DeliveryRate(source="globus", store_key="5011", fee_rub=0)]),
    )
    report = plan_checkout(basket, replies, request=request, plan=cart, in_stock_only=True, freshness=POLICY)
    assert not report.complete and not report.selected and report.delivery.recommendation is None
    assert report.total_rub is None and not basket.split_complete


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-CHECKOUT.basket", "R-NO-FABRICATION")
async def test_boolean_stock_cannot_prove_a_missing_bulk_quantity_or_overrule_zero(monkeypatch):
    offer, card = _globus()
    card.stock_max = None
    unknown = await _check(monkeypatch, offer, card)
    assert unknown.sale_terms.available is None and offer.sale_terms.available == 18
    assert not any(a.applied for a in price_offer(unknown, quantity=5, profile=ShopperProfile()).applications)
    card.stock_max = 0
    empty = await _check(monkeypatch, offer, card)
    assert not empty.freshness.stock_verified and not eligible_offer(empty, POLICY, in_stock_only=True)
    assert empty.price_rub == 193.99 and empty.in_stock is True  # search evidence remains inspectable


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-GROCERY-PRICING.offer", "R-COMPARE-BASKET.store")
@pytest.mark.parametrize(
    "updates",
    [
        {"wholesale_price_rub": 160},
        {"wholesale_min_qty": 8},
        {"wholesale_price_rub": None},
        {"wholesale_min_qty": None},
        {"card_price_rub": 164.99},
        {"package_type": "weight"},
    ],
)
async def test_verified_regular_price_is_not_proof_of_unmatched_wholesale_terms(monkeypatch, updates):
    offer, card = _globus()
    buyer = ShopperProfile(loyalty_programs=[])
    exact = await _check(monkeypatch, offer, card)
    assert price_offer(exact, quantity=5, profile=buyer).total_rub == 824.95
    changed = await _check(monkeypatch, offer, card.model_copy(update=updates))
    quote = price_offer(changed, quantity=5, profile=buyer)
    assert quote.total_rub == 969.95 and quote.savings_rub is None
    assert not any(a.applied for a in quote.applications)
    assert changed.price_rub == offer.price_rub == 193.99 and offer.promotions[0].confirmed
    assert not eligible_offer(
        await _check(monkeypatch, offer, card.model_copy(update={"store_id": 19})), POLICY, in_stock_only=True
    )


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-GROCERY-PRICING.offer", "R-GLOBUS-CONNECTOR.prices", "R-FIXTURES")
async def test_real_same_sku_card_retains_the_exact_card_rate_only(monkeypatch):
    offer, _ = _globus(1)
    text = (PACKAGES / "globus-connector/tests/fixtures/card_viola_live.html").read_text(encoding="utf-8")
    card, _ = parse_card_html(text)
    member = ShopperProfile(loyalty_programs=["globus_card"])
    confirmed = await _check(monkeypatch, offer, card)
    assert price_offer(confirmed, profile=member).total_rub == 176.99
    for current in (None, 169.99, 180.99):
        latest = await _check(monkeypatch, offer, card.model_copy(update={"card_price_rub": current}))
        assert latest.freshness.price_verified and price_offer(latest, profile=member).total_rub == 196.99


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-BASKET.lines", "R-METRO-CONNECTOR.prices", "R-FIXTURES")
async def test_metro_tier_requires_matching_online_channel_minimum_and_pack_price(monkeypatch):
    text = (PACKAGES / "metro-connector/tests/fixtures/search_online_levels_live.json").read_text(encoding="utf-8")
    row = parse_search_payload(json.loads(text))["items"][0]
    offer = MarketOffer(
        source="metro",
        product_id=row.slug,
        store_key=str(row.quoted_store_id),
        title=row.title,
        price_rub=row.price_rub,
        in_stock=row.in_stock,
        sale_terms=_sale_terms(row, "metro"),
    )
    card = MetroCardResponse.model_validate({**row.model_dump(), "store_id": row.quoted_store_id})
    line = BasketLine(query="молоко", quantity=3, unit="package")
    positive = await _check(monkeypatch, offer, card)
    assert quote_line(line, positive, use_online_tiers=True).line_total_rub == 654
    online = next(t for t in card.wholesale_tiers if t.channel == "online")
    for update in ({"channel": "in_store"}, {"price_unit": "per_kg"}, {"min_qty": 5}, {"price_rub": 180}):
        changed = card.model_copy(update={"wholesale_tiers": [online.model_copy(update=update)]})
        verified = await _check(monkeypatch, offer, changed)
        quote = quote_line(line, verified, use_online_tiers=True)
        assert quote.line_total_rub == 726 and quote.applied_min_qty is None
    assert offer.sale_terms.online_tiers == ((3, 218),)


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-CHECKOUT.basket", "R-COMPARE-BASKET.lines")
@pytest.mark.parametrize("legacy", [False, True])
async def test_two_queries_cannot_borrow_a_single_boolean_card_stock_confirmation(monkeypatch, legacy):
    offer, card = _globus(1)
    card.stock_max = None
    checked = await _check(monkeypatch, offer, card)
    queries = ["молоко", "Viola"]
    replies = [CompareResponse(query=q, complete=True, offers=[checked], cheapest_comparable=checked) for q in queries]
    plan = None if legacy else BasketPlan(items=[BasketLine(query=q, quantity=1, unit="package") for q in queries])
    basket = aggregate_basket(queries, replies, sources_queried=["globus"], plan=plan, in_stock_only=True)
    request = CheckoutRequest(
        profile=ShopperProfile(),
        delivery=DeliveryOptions(rates=[DeliveryRate(source="globus", store_key="5011", fee_rub=0)]),
    )
    report = plan_checkout(basket, replies, request=request, plan=plan, in_stock_only=True, freshness=POLICY)
    assert report.total_rub is None and not report.selected and not report.complete and "stock_unknown" in report.gaps


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-CHECKOUT.basket")
async def test_price_match_cannot_erase_an_order_limit_or_an_inconsistent_card_pack_size(monkeypatch):
    offer, card = _globus(2)
    card.stock_max = 100
    same = await _check(monkeypatch, offer, card)
    assert same.sale_terms.available == 18
    card.volume_ml = 500
    mismatch = await _check(monkeypatch, offer, card)
    assert not eligible_offer(mismatch, POLICY, in_stock_only=True)
    assert not mismatch.freshness.price_verified and mismatch.price_rub == 193.99


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-GROCERY-PRICING.offer", "R-LENTA-CONNECTOR.prices", "R-FIXTURES")
async def test_same_lenta_amount_cannot_change_from_card_to_subscription_during_verification(monkeypatch):
    from lenta_connector import parser
    from lenta_connector.models_output import LentaCardResponse, LentaProduct

    fixtures = PACKAGES / "lenta-connector/tests/fixtures"
    search = json.loads((fixtures / "search_milk.json").read_text(encoding="utf-8"))
    item = LentaProduct.model_validate(parser.parse_search(search)["items"][0])
    offer = MarketOffer(
        source="lenta",
        store_key=str(item.store_id),
        product_id=item.product_id,
        title=item.title,
        price_rub=item.price_rub,
        in_stock=True,
        sale_terms=_sale_terms(item, "lenta"),
    )
    buyer = ShopperProfile(loyalty_programs=["lenta_card"], subscriptions=[])
    with shopping.scenario({"checkout": {"profile": buyer}}):
        shopping.retain_terms(offer, item)
    raw = json.loads((fixtures / "card_milk.json").read_text(encoding="utf-8"))
    same = LentaCardResponse.model_validate(parser.parse_card(raw, product_id=item.product_id)[0])
    raw["prices"].update(isLoyaltyCardPrice=False, isSubscriptionPrice=True)
    changed = LentaCardResponse.model_validate(parser.parse_card(raw, product_id=item.product_id)[0])
    assert same.model_dump() == changed.model_dump()
    ok = await _check(monkeypatch, offer, same)
    assert price_offer(ok, profile=buyer).effective_price_rub == 229.99
    not_ok = await _check(monkeypatch, offer, changed)
    assert price_offer(not_ok, profile=buyer).effective_price_rub == 284.29
    assert "sale_terms_unverified" in not_ok.freshness.warnings


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-CHECKOUT.shelf", "R-NO-FABRICATION")
async def test_a_serialized_price_without_its_internal_qualifiers_never_reuses_prior_proof(monkeypatch):
    offer, card = _globus()
    verified = await _check(monkeypatch, offer, card)
    assert price_offer(verified, profile=ShopperProfile(), quantity=5).total_rub == 824.95

    async def only_public_card(source, target):
        return card.model_dump(mode="json", by_alias=False), ""

    monkeypatch.setattr(server, "_call_card_tool", only_public_card)
    checked = (await apply_freshness_policy([offer], POLICY, verify_offer=server.compare_verify_offer, now=NOW))[0]
    assert checked.freshness.price_verified and checked.freshness.stock_verified
    assert price_offer(checked, profile=ShopperProfile(), quantity=5).total_rub == 969.95
    assert "sale_terms_unverified" in checked.freshness.warnings
