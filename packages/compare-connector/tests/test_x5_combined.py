"""Exercise X5 offers from the native parsers through personalized comparison and discovery.

START_MODULE_CONTRACT
PURPOSE: Rank everyday offers and keep genuine member and pack requirements attached to the discount.
SCOPE: Offline native price tags and fixture replays with controlled labels, stock and a dated deal observation.
DEPENDS: compare_connector.server, grocery_pricing, promotion_rules, models_output, deal_adapters, deal_models, deals;
         X5 search parsers and native responses; mcp_core.sources; pytest.
LINKS: M-GROCERY-PRICING; M-COMPARE-DEAL-ADAPTERS; R-GROCERY-PRICING.offer; R-COMPARE-CHECKOUT.shelf;
       M-PEREKRESTOK-PARSER; M-ADAPTERS-GROCERY; R-PEREKRESTOK-CONNECTOR.prices;
       R-COMPARE-GROCERY-DEALS.roles; R-COMPARE-GROCERY-DEALS.eligibility; R-NO-FABRICATION.
KEYWORDS: Х5 Клуб, minimum packs, withheld discount, coupon suffix, waived codes, struck price.
END_MODULE_CONTRACT
START_MODULE_MAP
  _compare / _milk: Replay the two native searches through compare_prices, replacing only store I/O.
  _alternative: Evaluate the same observed promotion separately from an actual pack purchase.
  test_*: Check sale ranking, shelf and multi-pack totals, stock, membership and complete conditions.
END_MODULE_MAP
"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.deal_adapters import collect_native
from compare_connector.deal_models import DealRequest
from compare_connector.deals import rank_deals
from compare_connector.grocery_pricing import price_offer
from compare_connector.models_output import OfferFreshness, SaleTerms
from compare_connector.promotion_rules import ShopperProfile
from mcp_core.sources import BY_NAME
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


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize("waiver", ["Акция без купона и промокода", "Купон не требуется"])
async def test_perekrestok_waived_codes_do_not_rank_the_struck_price(monkeypatch, waiver):
    prices = {"price": 14900, "grossPrice": 19900, "discountMinimumAmount": 0}
    items = [
        {
            "masterData": {"plu": plu},
            "title": "Чай",
            "balanceState": "many",
            "priceTag": {**prices, "discountCondition": label},
        }
        for plu, label in (("555001", waiver), ("555002", f"{waiver}, только по карте"), ("555003", "по промокоду"))
    ]

    async def search(**kwargs):
        rows, _ = parse_search_feed({"content": {"items": items}}, limit=kwargs["limit"])
        return PerekrestokSearchResponse(items=rows, count=len(rows))

    monkeypatch.setitem(server.SOURCES, "perekrestok", SimpleNamespace(perekrestok_search=search))
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    result = await server.compare_prices("чай", sources=["perekrestok"], per_source_limit=3)
    assert {row.product_id: (row.price_rub, row.price_native) for row in result.offers} == {
        "555001": (149, 149),
        "555002": (199, 199),
        "555003": (199, 199),
    }
    assert result.cheapest_comparable.product_id == "555001"
    assert result.cheapest_comparable.price_rub == 149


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


async def _milk(monkeypatch, *labels):
    source = BY_NAME["pyaterochka"]
    fixture = Path(__file__).resolve().parents[2] / source.package / "tests/fixtures/search_milk.json"
    product = json.loads(fixture.read_text(encoding="utf-8"))["products"][2]
    assert product["promo"]["rebate"]["units_to_activate"] == 3
    product["cpd_labels"] = [{"label": label} for label in labels]
    package = source.module.removesuffix(".server")
    items = import_module(f"{package}.parser").parse_search_products({"products": [product]})
    response = import_module(f"{package}.models_output").PyaterochkaSearchResponse

    async def search(**kwargs):
        return response(items=items, count=1)

    monkeypatch.setitem(server.SOURCES, "pyaterochka", SimpleNamespace(pyaterochka_search=search))
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    return await server.compare_prices(
        "молоко", sources=["pyaterochka"], options={"checkout": {"profile": {"loyalty_programs": ["x5_club"]}}}
    )


def _alternative(candidate, programs):
    # Give both price and stock one fixed observation clock so unknown age cannot mask eligibility.
    now = datetime(2026, 12, 30, tzinfo=UTC)
    offer = candidate.offer.model_copy(update={"freshness": OfferFreshness(fetched_at=now)})
    observed = replace(candidate, offer=offer, observed_at=now.isoformat())
    request = DealRequest(include_conditional=True, loyalty_profile={"loyalty_programs": programs})
    result = rank_deals(request, [observed], now=now)
    assert not result.promotions
    (alternative,) = result.alternatives
    return alternative


@pytest.mark.req(
    "R-PYATEROCHKA-CONNECTOR.prices",
    "R-GROCERY-PRICING.offer",
    "R-COMPARE-CHECKOUT.shelf",
    "R-COMPARE-GROCERY-DEALS.roles",
)
async def test_pyaterochka_member_still_needs_three_confirmed_packs(monkeypatch):
    with collect_native() as records:
        result = await _milk(monkeypatch, "Х5 Клуб")
        (candidate,) = records.values()
    assert result.cheapest_comparable.price_rub == 99.99
    assert result.personalized.personalized_price_rub == 99.99
    (rule,) = result.personalized.offers[0].applications
    assert not rule.applied and rule.required_quantity == 3 and rule.conditions_status == "not_eligible"
    (offer,) = result.offers
    member = ShopperProfile(loyalty_programs=["x5_club"])
    assert price_offer(offer, profile=member, quantity=3).total_rub == 299.97  # available, count unknown
    stocked = offer.model_copy(update={"sale_terms": SaleTerms(available=3)})
    for shopper in (ShopperProfile(), ShopperProfile(loyalty_programs=[])):
        assert price_offer(stocked, profile=shopper, quantity=3).total_rub == 299.97
    assert [price_offer(stocked, profile=member, quantity=q).total_rub for q in (1, 2, 3)] == [99.99, 199.98, 248.97]
    deal = _alternative(candidate, ["x5_club"])
    assert (deal.loyalty_program, deal.min_quantity, deal.quantity_unit) == ("x5_club", 3, "pcs")


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-COMPARE-GROCERY-DEALS.roles", "R-NO-FABRICATION")
async def test_pyaterochka_extra_coupon_label_is_never_dropped(monkeypatch):
    with collect_native() as records:
        result = await _milk(monkeypatch, "Х5 Клуб", "с купоном")
        (candidate,) = records.values()
    stocked = result.offers[0].model_copy(update={"sale_terms": SaleTerms(available=3)})
    cost = price_offer(stocked, profile=ShopperProfile(loyalty_programs=["x5_club"]), quantity=3)
    assert cost.total_rub == 299.97 and cost.applications[0].eligibility == "unknown"
    deal = _alternative(candidate, ["x5_club"])
    assert "с купоном" in deal.conditions and "от 3 шт" in deal.conditions
    assert deal.eligibility == "unknown" and deal.loyalty_program is None


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-COMPARE-GROCERY-DEALS.roles", "R-COMPARE-GROCERY-DEALS.eligibility")
@pytest.mark.parametrize(
    ("condition", "one", "pair", "minimum", "program", "eligibility"),
    [
        ("по карте Х5 Клуб", 149, 298, None, "x5_club", "eligible"),
        ("Х5 Клуб; от 2 шт", 199, 298, 2, "x5_club", "unknown"),
        ("Х5 Клуб; от 2 шт с купоном", 199, 398, None, None, "unknown"),
    ],
)
async def test_perekrestok_complete_label_agrees_for_checkout_and_deals(
    monkeypatch, condition, one, pair, minimum, program, eligibility
):
    with collect_native() as records:
        result = await _compare(monkeypatch, None, condition)
        (candidate,) = records.values()
    assert result.cheapest_comparable.price_rub == 199
    assert result.personalized.personalized_price_rub == one
    stocked = result.offers[0].model_copy(update={"sale_terms": SaleTerms(available=2)})
    assert price_offer(stocked, profile=ShopperProfile(loyalty_programs=["x5_club"]), quantity=2).total_rub == pair
    assert price_offer(stocked, profile=ShopperProfile(loyalty_programs=[]), quantity=2).total_rub == 398
    deal = _alternative(candidate, ["x5_club"])
    assert deal.conditions == condition and deal.conditional_price_rub == 149
    assert (deal.loyalty_program, deal.min_quantity, deal.eligibility) == (program, minimum, eligibility)
    if minimum:
        assert deal.quantity_unit == "pcs" and "cart_required" in deal.reasons
    if program:
        assert _alternative(candidate, []).eligibility == "not_eligible"
    else:
        assert "conditions_unknown" in deal.reasons
