"""Exercise one X5 offer from the native parser through the personalized comparison."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.grocery_pricing import price_offer
from compare_connector.models_output import SaleTerms
from compare_connector.promotion_rules import ShopperProfile
from perekrestok_connector.models_output import PerekrestokSearchResponse
from perekrestok_connector.parser import parse_search_feed


async def _compare(monkeypatch, minimum, condition="Х5 Клуб"):
    fixture = Path(__file__).resolve().parents[2] / "perekrestok-connector/tests/fixtures/search_coffee.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    payload["content"]["items"][0]["priceTag"] = {
        "price": 19900,
        "unitPriceWithConditionalDiscount": 14900,
        "discountMinimumAmount": minimum,
        "discountCondition": condition,
    }
    items, _ = parse_search_feed(payload, limit=1)

    async def search(**kwargs):
        return PerekrestokSearchResponse(items=items, count=1)

    monkeypatch.setitem(server.SOURCES, "perekrestok", SimpleNamespace(perekrestok_search=search))
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    return await server.compare_prices(
        "кофе", sources=["perekrestok"], options={"checkout": {"profile": {"loyalty_programs": ["x5_club"]}}}
    )


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-COMPARE-CHECKOUT.shelf", "R-PEREKRESTOK-CONNECTOR.prices")
async def test_compare_prices_never_quotes_the_two_pack_rate_for_one_member_pack(monkeypatch):
    result = await _compare(monkeypatch, 2)
    assert result.cheapest_comparable.price_rub == 199
    assert result.personalized.personalized_price_rub == 199
    (row,) = result.personalized.offers
    assert row.total_rub == 199 and row.savings_rub is None
    (rule,) = row.applications
    assert not rule.applied and rule.required_quantity == 2 and rule.conditions_status == "not_eligible"


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-NO-FABRICATION")
async def test_only_confirmed_stock_quantity_and_membership_unlock_the_combined_rate(monkeypatch):
    result = await _compare(monkeypatch, 2, "X5 Клуб")
    (offer,) = result.offers
    member = ShopperProfile(loyalty_programs=["x5_club"])
    # The native listing confirms availability, not a count of packs.
    assert price_offer(offer, profile=member, quantity=2).total_rub == 398
    stocked = offer.model_copy(update={"sale_terms": SaleTerms(available=2)})
    assert price_offer(stocked, profile=member, quantity=1).total_rub == 199
    assert price_offer(stocked, profile=ShopperProfile(loyalty_programs=[]), quantity=2).total_rub == 398
    pair = price_offer(stocked, profile=member, quantity=2)
    assert pair.total_rub == 298 and pair.savings_rub == 100
    (rule,) = pair.applications
    assert rule.applied and rule.required_quantity == 2 and "loyalty:x5_club" in rule.met_conditions


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-NO-FABRICATION")
@pytest.mark.parametrize("minimum", [True, -1, 1.5, "2 или 3", 10**20])
async def test_ambiguous_minimum_is_not_a_card_only_rate(monkeypatch, minimum):
    result = await _compare(monkeypatch, minimum)
    assert result.personalized.personalized_price_rub == 199
    (rule,) = result.personalized.offers[0].applications
    assert not rule.applied and rule.eligibility == "unknown"


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-NO-FABRICATION")
async def test_first_fragment_of_an_unknown_condition_does_not_prove_a_combined_discount(monkeypatch):
    result = await _compare(monkeypatch, 2, ["Х5 Клуб", "с купоном"])
    (offer,) = result.offers
    stocked = offer.model_copy(update={"sale_terms": SaleTerms(available=2)})
    pair = price_offer(stocked, profile=ShopperProfile(loyalty_programs=["x5_club"]), quantity=2)
    assert pair.total_rub == 398 and pair.savings_rub is None
    assert pair.applications[0].eligibility == "unknown"
