"""Pure declarations only: never a buyer account, promo code, or marketplace payload.

START_MODULE_CONTRACT
PURPOSE: Exercise closed, bounded promotion inputs and explicit, tri-state customer entitlements.
SCOPE: Local typed domain examples, no transport, no live offers or credentials.
DEPENDS: compare_connector.promotion_rules; pytest; Pydantic.
LINKS: M-GROCERY-PRICING; R-GROCERY-PRICING.profile; R-BASKET-PROMOTIONS.safety; R-INPUT-TRUST.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_profile_*: Reject secrets and coercions, distinguish omitted facts from explicit denials.
  test_*rule*: Reject contradictory or unbounded price and group declarations.
END_MODULE_MAP
"""

import pytest
from pydantic import ValidationError


@pytest.mark.req("R-GROCERY-PRICING.profile", "R-INPUT-TRUST")
@pytest.mark.parametrize(
    "fields",
    [
        {"password": "not-a-setting"},
        {"cookies": []},
        {"payment_card": {}},
        {"loyalty_programs": ["unrecognized"]},
        {"loyalty_programs": ["x5_club"] * 100},
        {"subscriptions": "yandex_plus"},
        {"payment_methods": ["yandex_plus"]},
        {"first_order_eligible": {"lavka": "false"}},
        {"existing_customer": {"lavka": 1}},
        {"first_order_eligible": {"store with spaces": True}},
    ],
)
def test_profile_only_accepts_explicit_capabilities_and_strict_boolean_facts(fields):
    from compare_connector.promotion_rules import ShopperProfile

    with pytest.raises(ValidationError) as error:
        ShopperProfile.model_validate(fields)
    assert "not-a-setting" not in str(error.value)


@pytest.mark.req("R-GROCERY-PRICING.profile")
def test_profile_conjunction_and_new_customer_are_not_inferred_from_first_order():
    from compare_connector.promotion_rules import OfferPromotion, ShopperProfile, check_entitlement

    term = OfferPromotion(
        promotion_id="member",
        kind="loyalty",
        unit_price_rub=90,
        confirmed=True,
        loyalty_program="x5_club",
        subscription="yandex_plus",
        customer="existing",
    )
    card = {"loyalty_programs": ["x5_club"], "first_order_eligible": {"perekrestok": False}}
    buyer = ShopperProfile(**card, subscriptions=["yandex_plus"])
    assert check_entitlement("perekrestok", term, buyer).status == "unknown"
    existing = {"existing_customer": {"perekrestok": True}}
    assert check_entitlement("perekrestok", term, ShopperProfile(**card, **existing)).status == "unknown"
    assert check_entitlement("perekrestok", term, ShopperProfile(**card, subscriptions=[])).status == "not_eligible"
    eligible = ShopperProfile(**card, **existing, subscriptions=["yandex_plus"])
    assert check_entitlement("perekrestok", term, eligible).status == "eligible"
    assert check_entitlement("pyaterochka", term, eligible).status == "unknown"
    new = OfferPromotion(promotion_id="signup", kind="conditional", unit_price_rub=50, customer="new", confirmed=True)
    assert check_entitlement("perekrestok", new, eligible).status == "not_eligible"
    assert (
        check_entitlement("perekrestok", new, ShopperProfile(existing_customer={"perekrestok": False})).status
        == "eligible"
    )


@pytest.mark.req("R-BASKET-PROMOTIONS.safety", "R-GROCERY-PRICING.profile")
@pytest.mark.parametrize(
    "updates",
    [
        {"discount_rub": True},
        {"discount_rub": "500"},
        {"discount_rub": float("inf")},
        {"discount_rub": -1},
        {"discount_rub": 0.001},
        {"percent_off": 5},
        {"percent_off": 101, "discount_rub": None},
        {"discount_rub": None},
        {"min_spend_rub": None},
        {"store_key": ""},
        {"stackability": "sometimes"},
        {"confirmed": "true"},
        {"max_applications": 0},
        {"max_applications": 2},
        {"kind": "bundle"},
        {"promo_code": "not-a-setting"},
        {"excludes": ["test"]},
    ],
)
def test_basket_rules_require_one_consistent_bounded_cash_benefit(updates):
    from compare_connector.promotion_rules import BasketPromotionRule

    data = {
        "source": "globus",
        "store_key": "1",
        "promotion_id": "test",
        "kind": "threshold",
        "min_spend_rub": 3000,
        "discount_rub": 500,
    }
    with pytest.raises(ValidationError):
        BasketPromotionRule.model_validate({**data, **updates})


@pytest.mark.req("R-BASKET-PROMOTIONS.safety")
@pytest.mark.parametrize(
    "criteria",
    [
        {},
        {"category": ""},
        {"category": "tea", "quantity": True},
        {"category": "tea", "quantity": 1.5},
        {"category": "tea", "quantity": 10**12},
        {"category": "tea", "products": [{"product_id": "1"}]},
        {"products": [{"product_id": "1"}] * 100},
        {"products": [{"product_id": ""}]},
    ],
)
def test_group_rules_use_one_exact_selector_with_whole_sale_units(criteria):
    from compare_connector.promotion_rules import PromotionGroup

    with pytest.raises(ValidationError):
        PromotionGroup.model_validate(criteria)


@pytest.mark.req("R-GROCERY-PRICING.profile", "R-BASKET-PROMOTIONS.safety")
@pytest.mark.parametrize(
    "updates",
    [
        {"unit_price_rub": True},
        {"unit_price_rub": float("nan")},
        {"unit_price_rub": 0},
        {"unit_price_rub": 44.001},
        {"min_qty": "2"},
        {"min_qty": 0},
        {"min_qty": 1},
        {"max_units": -5},
        {"loyalty_program": ""},
    ],
)
def test_offer_rule_never_rounds_a_threshold_or_coerces_bad_currency(updates):
    from compare_connector.promotion_rules import OfferPromotion

    data = {"promotion_id": "tier", "kind": "multi_buy", "unit_price_rub": 90, "min_qty": 2}
    with pytest.raises(ValidationError):
        OfferPromotion.model_validate({**data, **updates})
