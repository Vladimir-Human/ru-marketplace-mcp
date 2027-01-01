"""Storefront thresholds use actual automatic prices, not a subset chosen to reach a minimum.

START_MODULE_CONTRACT
PURPOSE: Check the spend basis against earlier compatible rates and genuine alternatives.
SCOPE: Offline, confirmed synthetic pack and basket terms on quoted sale units.
DEPENDS: pytest, compare_connector.basket_lines, promotion_rules, test_basket_promotions and test_checkout helpers.
LINKS: M-BASKET-PROMOTIONS; M-COMPARE-CHECKOUT; R-BASKET-PROMOTIONS.threshold; R-BASKET-PROMOTIONS.compatibility;
       R-COMPARE-CHECKOUT.basket; R-COMPARE-CHECKOUT.delivery.
KEYWORDS: net spend, repeat limits, shared stock, delivery.
END_MODULE_CONTRACT
START_MODULE_MAP
  _pairs: A repeatable, most-expensive-first promotion with an explicit fixed price per pair.
  test_*: Check payable amounts and applied rules on both sides of the minimum, including partial repeats.
END_MODULE_MAP
"""

import pytest
from compare_connector.basket_lines import BasketLine
from compare_connector.promotion_rules import OfferPromotion

from .test_basket_promotions import _price, _ref, _rule, _skus
from .test_checkout import _inputs, _offer, _plan, _rate


@pytest.mark.req("R-BASKET-PROMOTIONS.threshold", "R-BASKET-PROMOTIONS.compatibility")
@pytest.mark.parametrize("kind", ["multi_buy", "mix_match", "bundle", "wholesale", "free_item"])
def test_threshold_cannot_discard_an_automatic_price_to_reach_its_minimum(kind):
    # Every checkout costs 270 on the shelf and 250 after its automatic discount.
    items = {"milk": _ref("milk", 110, 2), "tea": _ref("tea", 50)}
    rules = []
    if kind == "wholesale":
        rate = OfferPromotion(
            promotion_id="rate", kind=kind, min_qty=2, unit_price_rub=100, confirmed=True, stackability="stackable"
        )
        items["milk"] = _ref("milk", 110, 2, terms=(rate,))
    elif kind == "free_item":
        items["tea"] = _ref("tea", 30)
        items["gift"] = _ref("gift", 20)
        rules.append(
            _rule(
                "rate", kind, groups=[_skus("gift")], min_spend_rub=250, spend_basis="regular", stackability="stackable"
            )
        )
    else:
        rules.append(
            _rule("rate", kind, groups=[_skus("milk", quantity=2)], bundle_price_rub=200, stackability="stackable")
        )

    def checkout(minimum, *, basis="after_discounts", **terms):
        spend = _rule(
            "spend", min_spend_rub=minimum, discount_rub=60, spend_basis=basis, stackability="stackable", **terms
        )
        return _price(items, spend, *rules)

    below = checkout(260)
    assert below.total_rub == 250
    assert {a.promotion_id: a.discount_rub for a in below.applications if a.applied} == {"rate": 20}
    assert next(a for a in below.applications if a.promotion_id == "spend").reasons == [
        "below_threshold_after_discounts"
    ]
    assert checkout(250.01).total_rub == 250
    assert checkout(250).total_rub == 190
    assert checkout(260, basis="regular").total_rub == 190
    assert checkout(260, excludes=["rate"]).total_rub == 210


def _pairs(price, limit):
    return _rule(
        "pair",
        "mix_match",
        groups=[_skus("A", "B", quantity=2)],
        selection="most_expensive",
        bundle_price_rub=price,
        max_applications=limit,
        stackability="stackable",
    )


@pytest.mark.req(
    "R-BASKET-PROMOTIONS.threshold",
    "R-BASKET-PROMOTIONS.compatibility",
    "R-COMPARE-CHECKOUT.basket",
    "R-COMPARE-CHECKOUT.delivery",
)
@pytest.mark.parametrize("kind", ["threshold", "coupon"])
@pytest.mark.parametrize("fee", [None, 20])
def test_net_spend_includes_a_profitable_set_even_when_the_full_repeat_saves_nothing(kind, fee):
    names = ("milk", "tea")
    lines = [BasketLine(query=q, unit="package", quantity=2) for q in names]
    inputs = _inputs(
        [_offer("A", 100, title="milk", store="1")],
        [_offer("B", 20, title="tea", store="1")],
        queries=names,
        lines=lines,
    )
    pair = _pairs(120, 2)
    spend = _rule(
        "spend",
        kind,
        min_spend_rub=200,
        discount_rub=100,
        spend_basis="after_discounts",
        stackability="stackable",
        coupon_eligible=True if kind == "coupon" else None,
    )
    options = {"profile": {}, "rules": [spend.model_dump(), pair.model_dump()]}
    if fee is not None:
        options["delivery"] = {"rates": [_rate("1", fee)]}
    report = _plan(inputs, options=options)

    # Two sets cost the full 240, but the two A packs alone cost 120 instead of 200.
    assert report.complete and report.standard_goods_rub == 240
    assert (report.personalized_goods_rub, report.total_rub) == (160, None if fee is None else 180)
    (order,) = report.selected
    assert [(a.promotion_id, a.application_count, a.discount_rub) for a in order.applications if a.applied] == [
        ("pair", 1, 80)
    ]
    assert next(a for a in order.applications if a.promotion_id == "spend").reasons == [
        "below_threshold_after_discounts"
    ]


@pytest.mark.req("R-BASKET-PROMOTIONS.threshold", "R-BASKET-PROMOTIONS.compatibility")
def test_net_spend_keeps_a_shorter_automatic_repeat_that_fits_with_another_group():
    items = {"milk": _ref("A", 100, 4), "tea": _ref("B", 10, 2)}
    pair = _pairs(140, 3)
    shared = _rule("shared", "multi_buy", groups=[_skus("A", quantity=2)], discount_rub=70, stackability="stackable")
    spend = _rule("spend", min_spend_rub=350, discount_rub=100, spend_basis="after_discounts", stackability="stackable")
    # Two pairs save the most alone, but one still fits after the other rule takes two A packs.
    result = _price(items, pair, shared, spend)
    assert result.total_rub == 290
    assert {a.promotion_id: (a.application_count, a.discount_rub) for a in result.applications if a.applied} == {
        "pair": (1, 60),
        "shared": (1, 70),
    }
