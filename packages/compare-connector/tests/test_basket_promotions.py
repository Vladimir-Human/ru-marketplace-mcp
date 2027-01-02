"""Known cash checkout arithmetic on chosen domain offers, not simulated marketplace pages.

START_MODULE_CONTRACT
PURPOSE: Preserve store and SKU boundaries, require complete conditions, expose only real group totals.
SCOPE: Offline quote_line, BasketOfferRef and StoreBasketTotal. No transport or chargeable actions.
DEPENDS: compare_connector.basket, basket_lines, basket_promotions, models_output, promotion_rules; pytest.
LINKS: M-BASKET-PROMOTIONS; R-BASKET-PROMOTIONS.groups; R-BASKET-PROMOTIONS.threshold;
       R-BASKET-PROMOTIONS.compatibility; R-BASKET-PROMOTIONS.safety; R-COMPARE-BASKET; R-NO-FABRICATION.
KEYWORDS: equal prices, SKU renaming, shared stock, mandatory discounts.
END_MODULE_CONTRACT
START_MODULE_MAP
  _ref: Real quantity quote with optional internal evidence that is not a wire price.
  _tied_rules: Two compatible groups competing for one of several equally priced packs.
  test_*: Store, group and delivery totals; eligibility, ambiguity, compatibility and spending limits.
END_MODULE_MAP
"""

import pytest
from compare_connector.basket import BasketOfferRef, StoreBasketTotal
from compare_connector.basket_lines import BasketLine, quote_line
from compare_connector.models_output import MarketOffer, SaleTerms


def _ref(pid, price, quantity=1, *, stock=20, branch="1", category="", terms=(), variant="", tiers=()):
    from compare_connector.promotion_rules import OfferPromotion

    # Typed seam for the internal, excluded fields carried from MarketOffer by the integrating adapter.
    class Selected(BasketOfferRef):
        category: str
        promotions: tuple[OfferPromotion, ...]

    offer = MarketOffer(
        source="globus",
        store_key=branch,
        product_id=pid,
        variant_id=variant,
        title="product",
        price_rub=price,
        in_stock=True,
        sale_terms=SaleTerms(available=stock, online_tiers=tiers),
    )
    line = BasketLine(query="product", quantity=quantity, unit="package")
    purchase = quote_line(line, offer, use_online_tiers=bool(tiers))
    assert purchase is not None
    return Selected(
        source=offer.source,
        store_key=offer.store_key,
        product_id=offer.product_id,
        variant_id=offer.variant_id,
        price_rub=price,
        in_stock=True,
        purchase=purchase,
        category=category,
        promotions=terms,
    )


def _skus(*ids, quantity=1):
    return {"products": [{"product_id": pid} for pid in ids], "quantity": quantity}


def _rule(pid, kind="threshold", **updates):
    from compare_connector.promotion_rules import BasketPromotionRule

    data = {"source": "globus", "store_key": "1", "promotion_id": pid, "kind": kind, "confirmed": True}
    return BasketPromotionRule.model_validate({**data, **updates})


def _price(items, *rules, **profile):
    from compare_connector.basket_promotions import price_group
    from compare_connector.promotion_rules import ShopperProfile

    return price_group(items, profile=ShopperProfile(**profile), rules=rules)


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.store")
def test_fixed_bundle_is_visible_only_as_a_group_and_the_delivery_cost_uses_the_same_price():
    from compare_connector.basket_promotions import price_store, promotion_total
    from compare_connector.promotion_rules import ShopperProfile

    items = {"pasta": _ref("a", 80, 2), "sauce": _ref("b", 60), "bread": _ref("c", 50)}
    row = StoreBasketTotal(
        source="globus",
        store_key="1",
        total_rub=270,
        complete_coverage=True,
        matched_items=list(items),
        item_prices_rub={"pasta": 160, "sauce": 60, "bread": 50},
        item_offers=items,
    )
    rule = _rule("meal", "bundle", groups=[_skus("a", quantity=2), _skus("b")], bundle_price_rub=190)
    before = row.model_copy(deep=True)
    assert price_store(row, profile=None, rules=[rule]).total_rub == 270
    result = price_store(row, profile=ShopperProfile(), rules=[rule])
    assert result.regular_total_rub == 270 and result.total_rub == 240 and result.savings_rub == 30
    use = result.applications[0]
    assert use.promotion_id == "meal" and use.kind == "bundle" and use.applied
    assert use.discount_rub == 30 and use.total_rub == 190 and use.basis and use.met_conditions
    assert {(p.product_id, p.sale_units) for p in use.participants} == {("a", 2), ("b", 1)}
    assert all("discount_rub" not in part.model_dump() for part in use.participants)
    assert promotion_total(items, profile=ShopperProfile(), rules=[rule]) == 240
    assert row == before


@pytest.mark.req("R-BASKET-PROMOTIONS.groups")
def test_mixed_categories_count_qualified_units_not_search_text():
    rule = _rule("mix", "mix_match", groups=[{"category": "A", "quantity": 2}, {"category": "B"}], percent_off=15)
    items = {"a1": _ref("1", 100, category="A"), "a2": _ref("2", 90, category="A"), "B": _ref("3", 70, category="B")}
    assert _price(items, rule).total_rub == 221
    items["B"] = _ref("3", 70, category="C")
    assert _price(items, rule).applications[0].eligibility == "not_eligible"
    items["B"] = _ref("3", 70)
    unknown = _price(items, rule)
    assert unknown.total_rub == 260 and unknown.applications[0].eligibility == "unknown"


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-BASKET-PROMOTIONS.safety")
def test_any_two_from_a_defined_group_counts_only_complete_sets_and_caps_applications():
    items = {"red": _ref("a", 100, 4), "green": _ref("b", 100, 1), "not included": _ref("c", 80)}
    pair = _rule("pair", "mix_match", groups=[_skus("a", "b", quantity=2)], bundle_price_rub=150, max_applications=4)
    assert _price(items, pair).total_rub == 480
    assert _price(items, pair).applications[0].application_count == 2
    cap = _rule("cap", "multi_buy", groups=[_skus("a", quantity=2)], discount_rub=40, max_applications=1)
    capped = _price(items, cap)
    assert capped.total_rub == 540 and capped.applications[0].participants[0].sale_units == 2
    assert capped.applications[0].total_rub == 160


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-BASKET-PROMOTIONS.safety")
def test_no_arbitrary_choice_of_expensive_units_from_a_larger_set_or_reuse_of_one_unit():
    items = {"red": _ref("a", 100), "green": _ref("b", 60), "yellow": _ref("c", 70)}
    groups = [_skus("a", "b", "c", quantity=2)]
    ambiguous = _rule("pair", "mix_match", groups=groups, bundle_price_rub=120)
    result = _price(items, ambiguous)
    assert result.total_rub == 230 and result.applications[0].eligibility == "unknown"
    cheapest = _rule("pair", "mix_match", groups=groups, bundle_price_rub=120, selection="cheapest")
    assert _price(items, cheapest).total_rub == 220
    assert _price(dict(reversed(items.items())), cheapest) == _price(items, cheapest)
    overlap = _rule("overlap", "bundle", groups=[_skus("a"), _skus("a", "d")], discount_rub=20)
    assert _price(items, overlap).total_rub == 230
    wrong_variant = {"red": _ref("a", 100, variant="large"), "green": items["green"]}
    assert _price(wrong_variant, cheapest).total_rub == 160


@pytest.mark.req("R-BASKET-PROMOTIONS.groups")
def test_missing_pack_shows_a_repriced_checkout_and_surplus_never_auto_adds():
    rule = _rule("extra", "bundle", groups=[_skus("milk", quantity=2), _skus("tea")], bundle_price_rub=190)
    items = {"milk": _ref("milk", 90), "tea": _ref("tea", 50)}
    quote = _price(items, rule)
    assert quote.total_rub == 140 and quote.savings_rub is None
    choice = quote.applications[0]
    assert not choice.applied and choice.eligibility == "not_eligible"
    assert choice.qualifying_total_rub == 190 and choice.additional_spend_rub == 50
    extra = choice.extra_purchases[0]
    assert (extra.product_id, extra.sale_units, extra.unit, extra.surplus) == ("milk", 1, "package", 1)
    for stock in (None, 1):
        blocked = _price({**items, "milk": _ref("milk", 90, stock=stock)}, rule)
        assert blocked.applications[0].additional_spend_rub is None
    assert _price({"milk": items["milk"]}, rule).applications[0].qualifying_total_rub is None


@pytest.mark.req("R-BASKET-PROMOTIONS.threshold")
def test_spend_threshold_checks_kopeks_and_percent_limits_without_inventing_an_extra_item():
    fixed = _rule("spend", min_spend_rub=3000, discount_rub=500)
    at = {"one": _ref("1", 1500.01), "two": _ref("2", 1499.99)}
    assert _price(at, fixed).total_rub == 2500
    below = _price({**at, "one": _ref("1", 1500)}, fixed)
    assert below.total_rub == 2999.99 and below.applications[0].spend_shortfall_rub == 0.01
    assert below.applications[0].additional_spend_rub is None
    percent = _rule("ten", min_spend_rub=3000, percent_off=10, max_discount_rub=250)
    assert _price(at, percent).total_rub == 2750
    small = _rule("ten", min_spend_rub=1, percent_off=10)
    assert _price({"p": _ref("p", 10.05)}, small).total_rub == 9.04


@pytest.mark.req("R-BASKET-PROMOTIONS.threshold", "R-NO-FABRICATION")
def test_free_item_has_to_be_present_and_cannot_fund_its_own_threshold():
    gift = _rule("gift", "free_item", groups=[_skus("milk")], min_spend_rub=300)
    milk = _ref("milk", 60)
    below = {"other": _ref("a", 250), "milk": milk}
    assert _price(below, gift).total_rub == 310
    assert _price({"other": _ref("a", 350)}, gift).total_rub == 350
    paid = _price({"other": _ref("a", 300), "milk": milk}, gift)
    assert paid.total_rub == 300 and paid.applications[0].discount_rub == 60
    assert paid.applications[0].total_rub == 0


@pytest.mark.req("R-BASKET-PROMOTIONS.compatibility", "R-BASKET-PROMOTIONS.threshold")
@pytest.mark.parametrize(
    ("stackability", "basis", "total"),
    [
        ("unknown", "regular", 150),
        ("exclusive", "regular", 150),
        ("stackable", "unknown", 150),
        ("stackable", "after_discounts", 150),
        ("stackable", "regular", 120),
    ],
)
def test_only_explicit_compatible_discount_bases_stack(stackability, basis, total):
    items = {"box": _ref("a", 100, 2)}
    pair = _rule("two", "multi_buy", groups=[_skus("a", quantity=2)], bundle_price_rub=150, stackability="stackable")
    spend = _rule("spend", min_spend_rub=180, discount_rub=30, stackability=stackability, spend_basis=basis)
    result = _price(items, pair, spend)
    assert result == _price(items, spend, pair)
    assert result.total_rub == total
    assert sum(app.discount_rub or 0 for app in result.applications) == 200 - total
    assert all(app.applied or app.reasons for app in result.applications)


@pytest.mark.req("R-BASKET-PROMOTIONS.compatibility")
def test_choose_cheapest_feasible_combination_not_greedy_and_honor_shop_precedence():
    items = {"one": _ref("a", 100), "two": _ref("b", 100)}
    common = {"stackability": "stackable", "min_spend_rub": 50, "spend_basis": "regular"}
    first = _rule("first", discount_rub=30, **common)
    second = _rule("second", discount_rub=40, **common)
    solo = _rule("solo", discount_rub=60, excludes=["first", "second"], **common)
    combined = _price(items, solo, first, second)
    assert combined.total_rub == 130
    assert {a.promotion_id for a in combined.applications if a.applied} == {"first", "second"}
    precedence = _rule("forced", discount_rub=20, excludes=["first", "second"], priority=10, **common)
    assert _price(items, first, second, precedence).total_rub == 180


@pytest.mark.req("R-BASKET-PROMOTIONS.compatibility", "R-GROCERY-PRICING.profile")
def test_card_and_coupon_qualify_independently_and_never_stack_by_default():
    from compare_connector.promotion_rules import OfferPromotion

    card = OfferPromotion(
        promotion_id="club", kind="loyalty", unit_price_rub=80, loyalty_program="globus_card", confirmed=True
    )
    items = {"one": _ref("a", 100, 2, terms=(card,)), "two": _ref("b", 100)}
    code = _rule("discount", "coupon", discount_rub=50)
    unknown = _price(items, code, loyalty_programs=["globus_card"])
    assert unknown.total_rub == 260
    assert next(a for a in unknown.applications if a.kind == "coupon").shopper_eligibility == "unknown"
    confirmed = _rule("discount", "coupon", discount_rub=50, coupon_eligible=True)
    best = _price(items, confirmed, loyalty_programs=["globus_card"])
    assert best.total_rub == 250 and sum(a.applied for a in best.applications) == 1


@pytest.mark.req("R-BASKET-PROMOTIONS.compatibility", "R-COMPARE-BASKET.lines")
def test_online_tier_and_new_offer_are_alternatives_never_double_counted():
    tiered = {"tea": _ref("tea", 100, 3, tiers=((3, 85),))}
    lower = _rule("less", min_spend_rub=200, discount_rub=30)
    higher = _rule("more", min_spend_rub=200, discount_rub=50)
    assert _price(tiered, lower).total_rub == 255
    result = _price(tiered, higher)
    assert result.regular_total_rub == 300 and result.base_total_rub == 255 and result.total_rub == 250
    assert result.savings_rub == 50


@pytest.mark.req("R-BASKET-PROMOTIONS.safety", "R-COMPARE-BASKET.store", "R-NO-FABRICATION")
def test_no_savings_from_other_branches_partial_refs_bad_stock_or_unknown_weight():
    from compare_connector.basket_promotions import price_store
    from compare_connector.promotion_rules import ShopperProfile

    offer = _ref("a", 80, stock=1)
    spend = _rule("cheap", min_spend_rub=50, discount_rub=20)
    assert _price({}, spend).total_rub is None
    assert _price({"first": offer, "another": offer}, spend).total_rub is None
    elsewhere = _ref("b", 100, branch="2")
    assert _price({"first": offer, "second": elsewhere}, spend).total_rub is None
    assert _price({"second": elsewhere}, spend).total_rub == 100
    assert _price({"missing": BasketOfferRef(source="globus", store_key="1")}, spend).total_rub is None
    missing = StoreBasketTotal(source="globus", store_key="1", total_rub=100, item_prices_rub={"p": 100})
    assert price_store(missing, profile=ShopperProfile(), rules=[spend]).total_rub == 100
    uncertain = _ref("a", 100, 2, stock=None)
    assert _price({"one": uncertain}, spend).applications[0].eligibility == "unknown"
    estimated = _ref("a", 100)
    estimated.purchase.estimated = True
    assert _price({"one": estimated}, spend).total_rub == 100
    estimated.in_stock = False
    assert _price({"one": estimated}, spend).total_rub is None


@pytest.mark.req("R-BASKET-PROMOTIONS.safety")
def test_bounded_solver_refuses_duplicate_rule_ids_and_oversize_carts_instead_of_truncating():
    one = _ref("1", 80)
    spend = _rule("spend", min_spend_rub=50, discount_rub=20)
    with pytest.raises(ValueError):
        _price({"item": one}, spend, spend)
    with pytest.raises(ValueError):
        _price({f"item{i}": one for i in range(16)}, spend)
    with pytest.raises(ValueError):
        _price({"item": one}, *[_rule(f"rule{i}", min_spend_rub=50, discount_rub=20) for i in range(100)])


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-BASKET-PROMOTIONS.compatibility", "R-BASKET-PROMOTIONS.threshold")
def test_shared_sku_counts_the_order_minimum_and_unit_cap_once_even_across_queries():
    from compare_connector.promotion_rules import OfferPromotion

    offer = OfferPromotion(
        promotion_id="pack",
        kind="multi_buy",
        unit_price_rub=80,
        min_qty=3,
        max_units=3,
        min_spend_rub=400,
        confirmed=True,
    )
    line = _ref("milk", 100, 2, terms=(offer,), stock=4)
    assert _price({"first": line}).total_rub == 200
    result = _price({"first": line, "second": line})
    assert result.total_rub == 340 and len(result.applications) == 1
    assert result.applications[0].participants[0].sale_units == 3


@pytest.mark.req("R-BASKET-PROMOTIONS.compatibility", "R-BASKET-PROMOTIONS.groups")
def test_two_fixed_replacements_may_not_spend_the_same_boxes_twice():
    items = {"one": _ref("a", 100, 2), "two": _ref("b", 50)}
    one = _rule("pair", "multi_buy", groups=[_skus("a", quantity=2)], bundle_price_rub=120, stackability="stackable")
    two = _rule("mix", "bundle", groups=[_skus("a"), _skus("b")], bundle_price_rub=50, stackability="stackable")
    assert _price(items, one, two).total_rub == 150


def _tied_rules(shared, *, name="mix", selection="cheapest"):
    mix = _rule(
        name,
        "mix_match",
        groups=[_skus(shared, "b", "c", quantity=2)],
        selection=selection,
        discount_rub=50,
        stackability="stackable",
    )
    bundle = _rule("bundle", "bundle", groups=[_skus(shared), _skus("d")], discount_rub=70, stackability="stackable")
    return mix, bundle


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-BASKET-PROMOTIONS.compatibility", "R-BASKET-PROMOTIONS.safety")
@pytest.mark.parametrize("name", ["any", "mix"])  # Before or after the fixed bundle in the solver.
@pytest.mark.parametrize(("selection", "forced"), [("cheapest", 90), ("most_expensive", 110)])
def test_tied_groups_use_distinct_packs_regardless_of_sku_spelling(name, selection, forced):
    for shared in ("z", "a"):
        items = {pid: _ref(pid, 100, stock=1) for pid in (shared, "b", "c", "d")}
        mix, bundle = _tied_rules(shared, name=name, selection=selection)
        # A strictly preferred pack cannot be exchanged, even for a better combined price.
        strict = {**items, shared: _ref(shared, forced)}
        assert _price(strict, mix, bundle).total_rub == 300 + forced - 70
        assert _price(strict, mix.model_copy(update={"priority": 1}), bundle).total_rub == 300 + forced - 50
        short = {key: item for key, item in items.items() if key != "c"}
        assert _price(short, mix, bundle).total_rub == 230
        unknown = _price({**items, "b": _ref("b", 100, 2, stock=None)}, mix, bundle)
        assert unknown.total_rub == 500 and not any(app.applied for app in unknown.applications)

        result = _price(items, mix, bundle)
        assert result == _price(dict(reversed(items.items())), bundle, mix)
        assert result.total_rub == 280 and not result.warnings
        assert {
            app.kind: sorted((p.product_id, p.sale_units) for p in app.participants)
            for app in result.applications
            if app.applied
        } == {"mix_match": [("b", 1), ("c", 1)], "bundle": sorted([(shared, 1), ("d", 1)])}


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-BASKET-PROMOTIONS.compatibility", "R-BASKET-PROMOTIONS.threshold")
def test_two_tied_groups_can_each_move_one_pack_without_skipping_an_automatic_price():
    items = {
        "a": _ref("a", 100, 2, category="fruit"),
        "b": _ref("b", 100, 2, category="fruit"),
        "c": _ref("c", 100, category="other"),
        "d": _ref("d", 100, category="other"),
    }
    common = {"stackability": "stackable"}
    first = _rule("first", "mix_match", groups=[{"category": "fruit", "quantity": 2}], discount_rub=50, **common)
    second = _rule("second", "mix_match", groups=[_skus("b", "c", quantity=2)], discount_rub=30, **common)
    third = _rule("third", "bundle", groups=[_skus("a"), _skus("d")], discount_rub=70, **common)
    post = _rule("post", min_spend_rub=480, spend_basis="after_discounts", discount_rub=100, **common)
    # Moving a -> b requires moving b -> c. The actual net spend is then below 480.
    result = _price(items, first, second, third, post)
    assert result.total_rub == 450
    assert {
        app.promotion_id: sorted((p.product_id, p.sale_units) for p in app.participants)
        for app in result.applications
        if app.applied
    } == {"first": [("a", 1), ("b", 1)], "second": [("b", 1), ("c", 1)], "third": [("a", 1), ("d", 1)]}


@pytest.mark.req("R-BASKET-PROMOTIONS.safety", "R-GROCERY-PRICING.offer")
def test_excessive_discounts_and_incomplete_terms_cannot_manufacture_a_free_cart():
    items = {"one": _ref("a", 100)}
    for rule in (
        _rule("over", min_spend_rub=100, discount_rub=120),
        _rule("free", min_spend_rub=100, discount_rub=100),
        _rule("possible", min_spend_rub=100, discount_rub=50, confirmed=False),
    ):
        price = _price(items, rule)
        assert price.total_rub == 100 and price.applications[0].eligibility == "unknown"


@pytest.mark.req("R-BASKET-PROMOTIONS.compatibility", "R-BASKET-PROMOTIONS.groups")
def test_repeat_limit_is_not_a_mandatory_greedy_purchase():
    items = {"one": _ref("a", 100, 4), "other": _ref("b", 100)}
    pairs = _rule(
        "pair",
        "multi_buy",
        groups=[_skus("a", quantity=2)],
        discount_rub=50,
        max_applications=2,
        stackability="stackable",
    )
    combo = _rule(
        "combo", "bundle", groups=[_skus("a", quantity=2), _skus("b")], discount_rub=80, stackability="stackable"
    )
    result = _price(items, pairs, combo)
    assert result.total_rub == 370
    assert {a.promotion_id: a.application_count for a in result.applications} == {"pair": 1, "combo": 1}
    assert next(a for a in result.applications if a.promotion_id == "pair").participants[0].sale_units == 2


@pytest.mark.req("R-BASKET-PROMOTIONS.compatibility")
def test_equal_priority_uses_the_price_not_the_number_of_promotions():
    common = {"priority": 3, "stackability": "stackable", "spend_basis": "regular", "min_spend_rub": 100}
    single = _rule("single", discount_rub=90, excludes=["a", "b"], **common)
    a = _rule("a", discount_rub=50, **common)
    b = _rule("b", discount_rub=20, **common)
    assert _price({"p": _ref("p", 200)}, a, b, single).total_rub == 110


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-BASKET-PROMOTIONS.threshold")
def test_extra_pack_reprices_the_whole_checkout_only_if_a_known_order_would_qualify():
    from compare_connector.promotion_rules import OfferPromotion

    tier = OfferPromotion(
        promotion_id="conditional", kind="multi_buy", unit_price_rub=80, min_qty=2, min_spend_rub=250, confirmed=True
    )
    items = {"milk": _ref("a", 100, terms=(tier,)), "bread": _ref("b", 60)}
    result = _price(items)
    assert result.total_rub == 160
    assert result.applications[0].qualifying_total_rub == 220
    assert result.applications[0].additional_spend_rub == 60


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-BASKET-PROMOTIONS.safety")
def test_unknown_second_line_does_not_turn_an_extra_pack_quote_into_a_whole_cart():
    from compare_connector.promotion_rules import OfferPromotion

    tier = OfferPromotion(promotion_id="pair", kind="multi_buy", unit_price_rub=80, min_qty=2, confirmed=True)
    items = {"milk": _ref("a", 100, terms=(tier,)), "bread": _ref("b", 60, 2, stock=None)}
    choice = _price(items).applications[0]
    assert choice.qualifying_total_rub is None and choice.additional_spend_rub is None


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-BASKET-PROMOTIONS.compatibility")
def test_optional_repeats_do_not_buy_a_second_set_above_its_regular_value():
    items = {"high": _ref("a", 100, 2), "low": _ref("b", 20, 2)}
    rule = _rule(
        "pair",
        "mix_match",
        groups=[_skus("a", "b", quantity=2)],
        bundle_price_rub=100,
        max_applications=2,
        selection="most_expensive",
    )
    priced = _price(items, rule)
    assert priced.total_rub == 140 and priced.applications[0].application_count == 1
    assert [(p.product_id, p.sale_units) for p in priced.applications[0].participants] == [("a", 2)]


@pytest.mark.req("R-BASKET-PROMOTIONS.compatibility")
def test_equal_top_precedence_is_not_broken_by_an_unrelated_lower_priority_discount():
    common = {"stackability": "stackable", "spend_basis": "regular", "min_spend_rub": 100}
    single = _rule("single", discount_rub=90, priority=3, excludes=["a", "b"], **common)
    other = _rule("a", discount_rub=50, priority=3, **common)
    extra = _rule("b", discount_rub=20, priority=1, **common)
    assert _price({"p": _ref("p", 200)}, other, extra, single).total_rub == 110


@pytest.mark.req("R-BASKET-PROMOTIONS.safety")
def test_legacy_row_cannot_silently_skip_rule_validation_before_dispatch():
    from compare_connector.basket_promotions import price_store
    from compare_connector.promotion_rules import ShopperProfile

    row = StoreBasketTotal(source="globus", store_key="1", total_rub=150)
    duplicate = _rule("order", min_spend_rub=100, discount_rub=10)
    with pytest.raises(ValueError):
        price_store(row, profile=ShopperProfile(), rules=[duplicate, duplicate])
