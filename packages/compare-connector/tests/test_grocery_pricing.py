"""Eligibility and cost of one real domain offer, independent of the source adapters.

START_MODULE_CONTRACT
PURPOSE: Show reasons for per-offer promotions without ever replacing the everyday price.
SCOPE: Typed domain cases only. No invented HTML, requests, credentials or buyer data.
DEPENDS: compare_connector.grocery_pricing, promotion_rules, models_output; pytest.
LINKS: M-GROCERY-PRICING; R-GROCERY-PRICING.profile; R-GROCERY-PRICING.offer; R-YANDEX-PAY-WORDING;
       R-COMPARE-CONDITIONAL-SUMMARY; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: Native prerequisites, buyer facts, stock, pack quantities, spend and safe exclusions.
END_MODULE_MAP
"""

import pytest
from compare_connector.models_output import MarketOffer, SaleTerms


def _offer(**updates):
    fields = {"source": "globus", "store_key": "1", "product_id": "item", "price_rub": 100, "in_stock": True}
    return MarketOffer(**{**fields, **updates})


@pytest.mark.req(
    "R-GROCERY-PRICING.offer", "R-GROCERY-PRICING.profile", "R-COMPARE-CONDITIONAL-SUMMARY.no-rank-mutation"
)
@pytest.mark.parametrize(
    ("source", "program", "condition"),
    [
        ("magnit", "magnit_plus", None),
        ("globus", "globus_card", None),
        ("auchan", "auchan_card", None),
        ("av", "vkusomania", None),
        ("dixy", "dixy_club", None),
        ("lenta", "lenta_card", None),
        ("pyaterochka", "x5_club", "Х5 Клуб"),
        ("perekrestok", "x5_club", "X5 Клуб"),
    ],
)
def test_membership_must_be_explicit_and_everyday_ranking_is_untouched(source, program, condition):
    from compare_connector.grocery_pricing import native_promotions, price_offer
    from compare_connector.promotion_rules import ShopperProfile

    offer = _offer(source=source)
    before = offer.model_copy(deep=True)
    terms = native_promotions(offer, card_price_rub=72.95, promo_condition=condition)
    ordinary = price_offer(offer, profile=None, promotions=terms)
    assert ordinary.effective_price_rub == 100 and not ordinary.applications
    unknown = price_offer(offer, profile=ShopperProfile(), promotions=terms)
    assert unknown.effective_price_rub == 100 and unknown.applications[0].shopper_eligibility == "unknown"
    denied = price_offer(offer, profile=ShopperProfile(loyalty_programs=[]), promotions=terms)
    assert denied.effective_price_rub == 100 and denied.applications[0].shopper_eligibility == "not_eligible"
    assert program in " ".join(denied.applications[0].reasons)
    paid = price_offer(offer, profile=ShopperProfile(loyalty_programs=[program]), promotions=terms)
    assert paid.regular_price_rub == 100 and paid.effective_price_rub == 72.95 and paid.savings_rub == 27.05
    assert paid.applications[0].applied and paid.applications[0].kind == "loyalty"
    assert paid.applications[0].conditional_price_rub == 72.95
    assert offer == before and offer.price_native == 100


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-YANDEX-PAY-WORDING.text")
def test_yandex_pay_is_not_a_subscription_and_ambiguous_plus_pay_is_not_a_quote():
    from compare_connector.grocery_pricing import price_offer
    from compare_connector.promotion_rules import ShopperProfile

    plus = ShopperProfile(subscriptions=["yandex_plus"])
    pay = ShopperProfile(payment_methods=["yandex_pay"])
    market = _offer(source="yandex_market", price_with_subscription_rub=94)
    assert price_offer(market, profile=plus).effective_price_rub == 100
    assert price_offer(market, profile=pay).effective_price_rub == 94
    for store in ("lavka", "yandex_eda"):
        offer = _offer(source=store, price_with_subscription_rub=49)
        for customer in (plus, pay):
            result = price_offer(offer, profile=customer)
            assert result.effective_price_rub == 100
            assert result.applications[0].eligibility == "unknown"


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-GROCERY-PRICING.profile")
def test_explicit_subscription_and_first_order_are_separate_source_specific_facts():
    from compare_connector.grocery_pricing import native_promotions, price_offer
    from compare_connector.promotion_rules import OfferPromotion, ShopperProfile

    offer = _offer(source="lavka")
    first = native_promotions(offer, first_order_price_rub=50)
    sub = OfferPromotion(
        promotion_id="plus", kind="subscription", subscription="yandex_plus", unit_price_rub=80, confirmed=True
    )
    terms = (*first, sub)
    for facts, status in (({}, "unknown"), ({"lavka": False}, "not_eligible"), ({"globus": True}, "unknown")):
        buyer = ShopperProfile(subscriptions=["yandex_plus"], first_order_eligible=facts)
        quote = price_offer(offer, profile=buyer, promotions=terms)
        assert quote.total_rub == 80
        assert next(a for a in quote.applications if a.kind == "first_order").shopper_eligibility == status
    eligible = ShopperProfile(subscriptions=["yandex_plus"], first_order_eligible={"lavka": True})
    quote = price_offer(offer, profile=eligible, promotions=terms)
    assert quote.total_rub == 50 and [a.kind for a in quote.applications if a.applied] == ["first_order"]
    assert "first_order_eligible" not in quote.model_dump_json()


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-BASKET-PROMOTIONS.groups")
def test_multi_buy_compares_real_packs_not_inner_pieces_and_prices_extra_units_separately():
    from compare_connector.grocery_pricing import native_promotions, price_offer
    from compare_connector.promotion_rules import ShopperProfile

    offer = _offer(package_quantity=10, unit_price_unit="pcs", sale_terms=SaleTerms(available=5))
    terms = native_promotions(offer, wholesale_price_rub=80, wholesale_min_qty=3)
    partial = price_offer(offer, profile=ShopperProfile(), quantity=2, promotions=terms)
    assert partial.total_rub == 200 and partial.savings_rub is None
    missed = partial.applications[0]
    assert missed.shopper_eligibility == "eligible" and missed.conditions_status == "not_eligible"
    assert missed.required_quantity == 3 and missed.additional_spend_rub == 40
    assert missed.qualifying_total_rub == 240 and missed.extra_purchases[0].sale_units == 1
    assert not missed.applied and missed.discount_rub is None
    actual = price_offer(offer, profile=ShopperProfile(), quantity=3, promotions=terms)
    assert actual.effective_price_rub == 80 and actual.total_rub == 240 and actual.savings_rub == 60
    assert actual.applications[0].conditions_status == "eligible"
    unknown = _offer()
    short = price_offer(unknown, profile=ShopperProfile(), quantity=3, promotions=terms)
    assert short.total_rub == 300 and short.applications[0].eligibility == "unknown"
    assert price_offer(offer, profile=ShopperProfile(), quantity=6, promotions=terms).total_rub is None


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-BASKET-PROMOTIONS.threshold")
def test_unknown_minimum_and_unobserved_order_total_do_not_activate_discounts():
    from compare_connector.grocery_pricing import native_promotions, price_offer
    from compare_connector.promotion_rules import OfferPromotion, ShopperProfile

    offer = _offer()
    unverified = OfferPromotion(promotion_id="pending", kind="conditional", unit_price_rub=11)
    spend = OfferPromotion(
        promotion_id="spend", kind="conditional", unit_price_rub=20, min_spend_rub=50, confirmed=True
    )
    terms = (*native_promotions(offer, wholesale_price_rub=25), spend, unverified)
    quote = price_offer(offer, profile=ShopperProfile(), promotions=terms)
    assert quote.effective_price_rub == 100 and len(quote.applications) == 3
    assert all(rule.eligibility == "unknown" and rule.reasons for rule in quote.applications)


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-NO-FABRICATION")
@pytest.mark.parametrize("condition", [None, "Х5 Клуб / акция", "от суммы корзины", "от 2 шт с подпиской"])
def test_ambiguous_x5_badge_never_becomes_a_plain_card_discount(condition):
    from compare_connector.grocery_pricing import native_promotions, price_offer
    from compare_connector.promotion_rules import ShopperProfile

    offer = _offer(source="pyaterochka")
    terms = native_promotions(offer, card_price_rub=55, promo_condition=condition)
    result = price_offer(offer, profile=ShopperProfile(loyalty_programs=["x5_club"]), promotions=terms)
    assert result.total_rub == 100 and result.applications[0].eligibility == "unknown"


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-NO-FABRICATION")
@pytest.mark.parametrize("kind", ["bonus", "cashback", "regular", "conditional"])
def test_no_cash_value_for_points_or_an_unexplained_native_difference(kind):
    from compare_connector.grocery_pricing import price_offer
    from compare_connector.promotion_rules import ShopperProfile

    result = price_offer(
        _offer(price_native=27, price_kind=kind), profile=ShopperProfile(loyalty_programs=["globus_card"])
    )
    assert result.savings_rub is None and not any(term.applied for term in result.applications)
    assert result.effective_price_rub != 27


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-NO-FABRICATION", "R-COMPARE-CONDITIONAL-SUMMARY.safety")
@pytest.mark.parametrize(
    "updates",
    [
        {"currency": "cny"},
        {"in_stock": False},
        {"in_stock": None},
        {"price_kind": "aggregator_min"},
        {"price_rub": None},
        {"customs_duty_rub": 0},
        {"landed_price_rub": 130},
        {"customs_regime": "cross-border"},
        {"sale_terms": SaleTerms(basis="weight_step", step_kg=0.1)},
    ],
)
def test_an_ineligible_or_uncertain_offer_never_yields_a_discounted_rank_price(updates):
    from compare_connector.grocery_pricing import native_promotions, price_offer
    from compare_connector.promotion_rules import ShopperProfile

    offer = _offer(**updates)
    terms = native_promotions(offer, card_price_rub=50)
    quote = price_offer(offer, profile=ShopperProfile(loyalty_programs=["globus_card"]), promotions=terms)
    assert quote.effective_price_rub != 50 and quote.savings_rub is None
    assert not any(term.applied for term in quote.applications)
    if (
        offer.in_stock is False
        or offer.price_rub is None
        or offer.currency != "rub"
        or offer.price_kind == "aggregator_min"
    ):
        assert quote.effective_price_rub is None


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-BASKET-PROMOTIONS.safety")
@pytest.mark.parametrize("quantity", [True, -1, 0, 1.1, 10**12])
def test_invalid_quantity_is_not_a_free_or_rounded_purchase(quantity):
    from compare_connector.grocery_pricing import price_offer
    from compare_connector.promotion_rules import ShopperProfile

    with pytest.raises(ValueError):
        price_offer(_offer(), profile=ShopperProfile(), quantity=quantity)


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-BASKET-PROMOTIONS.safety")
@pytest.mark.parametrize(
    "change", [{"source": "lenta"}, {"store_key": "2"}, {"product_id": "other"}, {"variant_id": "other"}]
)
def test_retained_terms_cannot_cross_offer_identity(change):
    from compare_connector.grocery_pricing import native_promotions, price_offer
    from compare_connector.promotion_rules import ShopperProfile

    promo = native_promotions(_offer(), card_price_rub=75)
    quoted = price_offer(_offer(**change), profile=ShopperProfile(loyalty_programs=["globus_card"]), promotions=promo)
    assert quoted.total_rub == 100 and not quoted.applications[0].applied


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "stock", [SaleTerms(available=-1), SaleTerms(available=float("nan")), SaleTerms(available=2, stock_step=0)]
)
def test_malformed_stock_may_not_count_as_confirmed_even_for_one_pack(stock):
    from compare_connector.grocery_pricing import native_promotions, price_offer
    from compare_connector.promotion_rules import ShopperProfile

    offer = _offer(sale_terms=stock)
    terms = native_promotions(offer, card_price_rub=70)
    quoted = price_offer(offer, profile=ShopperProfile(loyalty_programs=["globus_card"]), promotions=terms)
    assert quoted.total_rub != 70 and not quoted.applications[0].applied


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-NO-FABRICATION")
def test_a_non_cash_benefit_is_never_labelled_a_conditional_cash_price():
    from compare_connector.grocery_pricing import price_offer
    from compare_connector.promotion_rules import OfferPromotion, ShopperProfile

    bonus = OfferPromotion(promotion_id="points", kind="bonus", unit_price_rub=10, confirmed=True)
    quoted = price_offer(_offer(), profile=ShopperProfile(), promotions=[bonus])
    assert quoted.total_rub == 100 and quoted.applications[0].conditional_price_rub is None
