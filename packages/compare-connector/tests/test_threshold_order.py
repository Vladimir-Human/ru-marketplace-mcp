"""Storefront thresholds use actual automatic prices, not a subset chosen to reach a minimum.

START_MODULE_CONTRACT
PURPOSE: Check the spend basis against earlier compatible rates and genuine alternatives.
SCOPE: Offline, confirmed synthetic pack and basket terms on quoted sale units.
DEPENDS: pytest, compare_connector.promotion_rules, test_basket_promotions domain helpers.
LINKS: M-BASKET-PROMOTIONS; R-BASKET-PROMOTIONS.threshold; R-BASKET-PROMOTIONS.compatibility.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: Check payable amounts and applied rules on both sides of the minimum.
END_MODULE_MAP
"""

import pytest
from compare_connector.promotion_rules import OfferPromotion

from .test_basket_promotions import _price, _ref, _rule, _skus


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
