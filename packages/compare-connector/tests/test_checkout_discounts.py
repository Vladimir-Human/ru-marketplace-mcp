"""Joint coupon and tariff counterexamples on real quantity, promotion and delivery planners.

START_MODULE_CONTRACT
PURPOSE: Keep optional coupon choices until charges, global limits and one-use claims can be compared.
SCOPE: Typed offers and simulated search. No external I/O, upstream markup, buyer account, receipt or fake solver.
DEPENDS: pytest, compare_connector basket_lines, checkout, grocery_pricing, promotion_rules, server;
         test_checkout and test_basket_promotions domain helpers.
LINKS: M-COMPARE-CHECKOUT; M-BASKET-PROMOTIONS; R-COMPARE-CHECKOUT.basket; R-COMPARE-CHECKOUT.delivery;
       R-COMPARE-BASKET.delivery; R-COMPARE-CHECKOUT.budget; R-BASKET-PROMOTIONS.compatibility;
       R-GROCERY-PRICING.profile; R-NO-FABRICATION.
KEYWORDS: storefront, tied packs, SKU renaming, delivered price, incomplete search.
END_MODULE_CONTRACT
START_MODULE_MAP
  _coupon / _options: Explicit terms and fees, never actual coupon codes.
  test_online_tier_* / test_tied_alternative_*: Resolve merchant priority across alternatives before tier pricing.
  test_*: Delivered versus goods-only optima, equal-price allocations, mandatory rules and search limits.
END_MODULE_MAP
"""

from __future__ import annotations

import pytest
from compare_connector.checkout import personalized_shelf
from compare_connector.grocery_pricing import native_promotions
from compare_connector.models_output import SaleTerms
from compare_connector.promotion_rules import OfferPromotion, ShopperProfile

from .test_basket_promotions import _tied_rules
from .test_checkout import _inputs, _offer, _plan, _rate, _spend, _tea


def _coupon(name, amount, *, store="A", **terms):
    return {
        "source": "globus",
        "store_key": store,
        "kind": "coupon",
        "promotion_id": name,
        "discount_rub": amount,
        "coupon_eligible": True,
        "confirmed": True,
        "stackability": "exclusive",
        **terms,
    }


def _options(rules, *rates, **delivery):
    return {"profile": {}, "rules": rules, "delivery": {"rates": list(rates), **delivery}}


def _applied(order):
    return {a.promotion_id: a.discount_rub for a in order.applications if a.applied}


@pytest.mark.req(
    "R-COMPARE-CHECKOUT.basket",
    "R-COMPARE-CHECKOUT.delivery",
    "R-COMPARE-CHECKOUT.budget",
    "R-BASKET-PROMOTIONS.compatibility",
)
def test_checkout_prices_tied_groups_consistently_and_keeps_repeat_search_bounded():
    from compare_connector.basket_lines import BasketLine

    def cart(shared, units):
        names = ("milk", "tea", "bread", "juice")
        lines = [BasketLine(query=q, unit="package", quantity=units) for q in names]
        offers = [
            [_offer(pid, 100, title=q, store="1", sale_terms=SaleTerms(available=units))]
            for pid, q in zip((shared, "b", "c", "d"), names, strict=True)
        ]
        rules = [{**rule.model_dump(), "max_applications": units} for rule in _tied_rules(shared)]
        return _inputs(*offers, queries=names, lines=lines), rules

    inputs, rules = cart("a", 64)  # 65 x 65 repeat counts, including declines, exceed the existing cap.
    limited = _plan(inputs, options=_options(rules, _rate("1", 0)))
    assert not limited.complete and "promotion_limit" in limited.gaps
    assert limited.goods_savings_rub is limited.net_savings_rub is limited.delivery.recommendation is None

    for shared in ("z", "a"):
        inputs, rules = cart(shared, 1)
        goods = _plan(inputs, options={"profile": {}, "rules": rules})
        delivered = _plan(inputs, options=_options(rules[::-1], _rate("1", 0)))
        assert goods.complete and delivered.complete and delivered.delivery.complete
        assert goods.standard_goods_rub == delivered.standard_total_rub == 400
        assert goods.personalized_goods_rub == delivered.personalized_goods_rub == delivered.total_rub == 280
        assert goods.goods_savings_rub == delivered.net_savings_rub == 120
        assert goods.selected == delivered.selected and _applied(delivered.selected[0]) == {"mix": 50, "bundle": 70}


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-BASKET-PROMOTIONS.compatibility")
def test_goods_only_can_decline_an_exclusive_coupon_in_favor_of_an_automatic_discount():
    inputs = _inputs([_offer("milk", 100)], [_tea(price=100)])
    rules = [_spend("A", 190, 60), _coupon("priority", 10, priority=1)]
    goods = _plan(inputs, options={"profile": {}, "rules": rules})
    delivered = _plan(inputs, options=_options(rules, _rate("A", 0)))

    assert (goods.personalized_goods_rub, delivered.personalized_goods_rub, delivered.total_rub) == (140, 140, 140)
    assert goods.complete and delivered.complete
    assert goods.standard_goods_rub == 200 and goods.goods_savings_rub == 60
    assert goods.total_rub is goods.delivery is None
    (selected,) = goods.selected
    assert selected == delivered.selected[0] == goods.stores[0].personalized
    assert _applied(selected) == {"spend": 60}
    declined = next(a for a in selected.applications if a.promotion_id == "priority")
    assert not declined.applied and declined.eligibility == "eligible" and "coupon_declined" in declined.reasons


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-BASKET-PROMOTIONS.compatibility")
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("discount", [10, 60])
async def test_online_tier_cannot_unlock_a_lower_priority_automatic_discount(monkeypatch, reverse, discount):
    from compare_connector import server

    async def search(query, limit):
        milk = query == "milk"
        terms = SaleTerms(available=5, online_tiers=((3, 80),) if milk else ())
        return [_offer(query, 100 if milk else 50, source="metro", store="10", title=query, sale_terms=terms)]

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"metro": search})
    monkeypatch.setattr(server, "SOURCES", {"metro": object()})
    lines = [{"query": q, "quantity": n, "unit": "package"} for q, n in (("milk", 3), ("tea", 1))]
    high = {**_spend("10", 200, discount), "source": "metro", "stackability": "exclusive", "priority": 10}
    low = {**high, "promotion_id": "larger", "discount_rub": 120, "priority": 1}
    options = {"checkout": {"profile": {}, "rules": [low, high] if reverse else [high, low]}}

    # The store resolves the same conflict even when its winner loses or ties the 3 x 80 + 50 quote.
    for tiers, base, paid in ((False, 350, 350 - discount), (True, 290, 290)):
        basket = await server.compare_basket(
            lines, sources=["metro"], use_online_tiers=tiers, options=options, eur_rub_rate=100
        )
        report = basket.checkout
        assert report.complete
        (order,) = report.selected
        assert {a.promotion_id for a in order.applications if a.eligibility == "eligible"} == {"spend", "larger"}
        assert basket.best_single_store_total_rub == report.standard_goods_rub == order.base_goods_rub == base
        assert report.personalized_goods_rub == order.goods_rub == paid
        assert report.goods_savings_rub == report.stores[0].savings_rub == base - paid
        assert _applied(order) == ({} if tiers else {"spend": discount})
        assert all(a.discount_rub is None for a in order.applications if not a.applied)


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-CHECKOUT.delivery", "R-BASKET-PROMOTIONS.compatibility")
@pytest.mark.parametrize("alternative", ["exclusive", "stackable"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("tiers", [False, True])
@pytest.mark.parametrize("fee", [None, 20])
async def test_tied_alternative_cannot_hide_precedence_within_a_stack(monkeypatch, alternative, reverse, tiers, fee):
    from compare_connector import server

    async def search(query, limit):
        milk = query == "milk"
        terms = SaleTerms(available=5, online_tiers=((3, 80),) if milk else ())
        return [_offer(query, 100 if milk else 50, source="metro", store="10", title=query, sale_terms=terms)]

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"metro": search})
    monkeypatch.setattr(server, "SOURCES", {"metro": object()})
    lines = [{"query": q, "quantity": n, "unit": "package"} for q, n in (("milk", 3), ("tea", 1))]
    common = {**_spend("10", 100, 10), "source": "metro", "stackability": "stackable", "spend_basis": "regular"}
    outer = {**common, "promotion_id": "outer", "priority": 10}
    solo = {**common, "promotion_id": "solo", "priority": 10, "discount_rub": 50, "stackability": alternative}
    high = {**common, "promotion_id": "high", "priority": 5, "excludes": ["low"]}
    low = {**common, "promotion_id": "low", "priority": 1, "discount_rub": 120}

    # Resolve high vs low within each stack before comparing the tied top rules.
    winner = (300, {"solo": 50})
    if alternative == "stackable":
        solo["excludes"] = ["outer"]
        winner = (290, {"solo": 50, "high": 10})  # Ties the separate tier quote.
    for rules, paid, applied in (
        ([outer, high, low], 330, {"outer": 10, "high": 10}),
        ([outer, solo, high], *winner),
        ([outer, solo, high, low], *winner),
    ):
        checkout = {"profile": {}, "rules": rules[::-1] if reverse else rules}
        if fee is not None:
            checkout["delivery"] = {"rates": [_rate("10", fee, source="metro")]}
        basket = await server.compare_basket(
            lines, sources=["metro"], use_online_tiers=tiers, options={"checkout": checkout}, eur_rub_rate=100
        )
        report = basket.checkout
        assert report.complete
        (order,) = report.selected
        assert {a.promotion_id for a in order.applications if a.eligibility == "eligible"} == {
            rule["promotion_id"] for rule in rules
        }
        base = 290 if tiers else 350
        if tiers:
            paid, applied = 290, {}
        assert basket.best_single_store_total_rub == report.standard_goods_rub == order.base_goods_rub == base
        assert (report.personalized_goods_rub, report.total_rub, _applied(order)) == (
            paid,
            paid + fee if fee is not None else None,
            applied,
        )
        assert order.goods_rub == paid and report.goods_savings_rub == base - paid
        assert all(a.discount_rub is None for a in order.applications if not a.applied)


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-BASKET-PROMOTIONS.groups", "R-BASKET-PROMOTIONS.safety")
def test_text_and_quantity_baskets_pick_the_same_store_with_confirmed_shared_sku_stock():
    sku = _offer("sku", 100, title="milk reserve")
    cheaper = _offer("other", 70, store="B", title="milk reserve")
    options = _options([_spend("A", 190, 60)], _rate("A", 0), _rate("B", 0))
    args = ([sku], [sku, cheaper])
    text = _plan(_inputs(*args, queries=("milk", "milk reserve"), legacy=True), options=options)
    quantity = _plan(_inputs(*args, queries=("milk", "milk reserve")), options=options)

    assert (text.total_rub, quantity.total_rub) == (140, 140)
    assert text.complete and quantity.complete
    for result in (text, quantity):
        assert result.delivery.recommendation == "single" and result.standard_total_rub == 170
        assert [plan.total_rub for plan in result.delivery.plans] == [140, 170]
        (order,) = result.selected
        assert order.store_key == "A" and _applied(order) == {"spend": 60}
        assert [(row.product_id, row.sale_units, row.available_sale_units) for row in order.lines] == [
            ("sku", 1, 10)
        ] * 2


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-BASKET-PROMOTIONS.safety")
@pytest.mark.parametrize("shortage", [1, None])
@pytest.mark.parametrize("legacy", [False, True])
def test_alias_does_not_borrow_confirmed_stock_from_another_report(shortage, legacy):
    sku = _offer("sku", 100, title="milk reserve")
    alias = sku.model_copy(update={"sale_terms": SaleTerms(available=shortage)})
    cheaper = _offer("other", 70, store="B", title="milk reserve")
    options = _options([_spend("A", 190, 60)], _rate("A", 0), _rate("B", 0))
    for reports in ((sku, alias), (alias, sku)):
        inputs = _inputs([reports[0]], [reports[1], cheaper], queries=("milk", "milk reserve"), legacy=legacy)
        result = _plan(inputs, options=options)
        assert result.total_rub == result.personalized_goods_rub == 170
        assert {order.store_key for order in result.selected} == {"A", "B"}
        assert not any(_applied(order) for order in result.selected)
        assert ("stock_unknown" in result.gaps) == (shortage is None)
        assert result.complete == (shortage is not None)


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-COMPARE-BASKET.delivery", "R-BASKET-PROMOTIONS.compatibility")
def test_cheaper_delivered_single_uses_the_smaller_coupon_not_the_goods_winner():
    # The deeper discount makes A 180 + 50. The split costs 170 + 50. Only A at 200 is free.
    inputs = _inputs([_offer("milk", 110), _offer("remote", 70, store="B")], [_tea(price=100)])
    before = inputs[0].model_copy(deep=True)
    rules = [_coupon("larger", 30, min_spend_rub=200), _coupon("smaller", 10, min_spend_rub=200)]
    rates = [_rate("A", 50, free_from_rub=200), _rate("B", 0)]
    result = _plan(inputs, options=_options(rules, *rates))
    assert result.total_rub == 200 and result.delivery.recommendation == "single"
    assert result.complete and not result.gaps and result.delivery.complete
    assert (result.standard_goods_rub, result.personalized_goods_rub, result.goods_savings_rub) == (170, 170, 0)
    assert (result.standard_total_rub, result.net_savings_rub) == (210, 10)
    assert [(p.goods_rub, p.extra_rub, p.total_rub) for p in result.delivery.plans] == [(200, 0, 200), (170, 50, 220)]
    assert result.delivery.plans[1].net_savings_rub == -20
    (selected,) = result.selected
    assert selected.store_key == "A" and selected.base_goods_rub == 210 and selected.goods_rub == 200
    assert _applied(selected) == {"smaller": 10}
    skipped = next(a for a in selected.applications if a.promotion_id == "larger")
    assert skipped.eligibility == "eligible" and skipped.reasons and skipped.discount_rub is None
    shop = next(s for s in result.stores if s.store_key == "A")
    assert shop.personalized.goods_rub == 180 and _applied(shop.personalized) == {"larger": 30}
    assert (shop.savings_rub, shop.personalized_total_rub, shop.net_savings_rub) == (30, 200, 10)
    assert result == _plan(inputs, options=_options(rules[::-1], *rates[::-1])) and inputs[0] == before


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-BASKET-PROMOTIONS.threshold")
@pytest.mark.parametrize(
    "rate",
    [
        _rate("A", 50, free_from_rub=200),
        _rate("A", 0, min_order_rub=200),
        _rate("A", 0, small_order_below_rub=200, small_order_fee_rub=50),
    ],
)
def test_no_coupon_is_an_actual_opt_in_choice_for_minimums_waivers_and_surcharges(rate):
    inputs = _inputs([_offer("milk", 110)], [_tea(price=100)])
    result = _plan(inputs, options=_options([_coupon("thirty", 30)], rate))
    assert result.personalized_goods_rub == 180 and result.goods_savings_rub == 30
    assert result.total_rub == 210 and result.net_savings_rub == 0
    assert result.complete and result.delivery.plans[0].extra_rub == 0
    assert result.delivery.minimum_rejections == int("min_order_rub" in rate)
    (not_used,) = result.selected[0].applications
    assert not not_used.applied and not_used.eligibility == "eligible" and "coupon_declined" in not_used.reasons
    assert not_used.application_count == 0 and not_used.total_rub is not_used.discount_rub is None


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-BASKET-PROMOTIONS.compatibility")
def test_an_intermediate_stackable_subset_beats_all_none_and_every_single_coupon():
    inputs = _inputs([_offer("milk", 150)], [_tea(price=100)])
    rules = [
        _coupon(key, amount, stackability="stackable", spend_basis="regular", min_spend_rub=100)
        for key, amount in [("big", 35), ("medium", 15), ("small", 10)]
    ]
    result = _plan(inputs, options=_options(rules, _rate("A", 60, free_from_rub=225)))
    assert result.personalized_goods_rub == 190 and result.total_rub == 225 and result.complete
    assert _applied(result.selected[0]) == {"medium": 15, "small": 10}
    assert result.selected[0].goods_rub == result.delivery.plans[0].groups[0].goods_rub
    assert result.net_savings_rub == 25


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-BASKET-PROMOTIONS.compatibility")
def test_declining_a_coupon_keeps_the_automatic_rule_and_explicit_merchant_priority():
    inputs = _inputs([_offer("milk", 130)], [_tea(price=100)])
    common = {"stackability": "stackable", "spend_basis": "regular"}
    automatic = {**_spend("A", 100, 10), **common, "priority": 10, "excludes": ["blocked"]}
    rules = [automatic, _coupon("blocked", 30, priority=1, **common), _coupon("other", 25, **common)]
    result = _plan(inputs, options=_options(rules, _rate("A", 60, free_from_rub=200)))
    assert result.personalized_goods_rub == 195 and result.total_rub == 220
    assert _applied(result.selected[0]) == {"spend": 10}
    assert all(not a.applied for a in result.selected[0].applications if a.kind == "coupon")
    # An automatic discount cannot be removed to restore a better fee.
    mandatory = _plan(inputs, options=_options([_spend("A", 100, 40)], _rate("A", 60, free_from_rub=200)))
    assert mandatory.total_rub == 250 and mandatory.net_savings_rub == -20


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-BASKET-PROMOTIONS.groups", "R-COMPARE-BASKET.lines")
def test_repeated_sku_eligibility_and_stock_are_checked_on_the_same_order_for_every_coupon_choice():
    tier = OfferPromotion(promotion_id="pair", kind="multi_buy", min_qty=2, unit_price_rub=100, confirmed=True)

    def cart(stock):
        same = _offer("sku", 105, title="молоко запас", sale_terms=SaleTerms(available=stock), terms=(tier,))
        return _inputs([same], [same], queries=("молоко", "молоко запас"))

    options = _options([_coupon("thirty", 30)], _rate("A", 50, free_from_rub=200))
    result = _plan(cart(2), options=options)
    assert result.total_rub == 200 and result.personalized_goods_rub == 180
    assert _applied(result.selected[0]) == {"pair": 10}
    assert [row.line for row in result.selected[0].lines] == [1, 2]
    blocked = _plan(cart(1), options=options)
    assert not blocked.complete and blocked.total_rub is None and not blocked.selected


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.store")
@pytest.mark.parametrize("tie", [False, True])
def test_same_source_coupon_can_be_released_for_the_other_store_even_when_local_prices_tie(tie):
    inputs = _inputs([_offer("milk", 110)], [_tea(price=100, store="B")])
    rules = [_coupon("common", 10), _coupon("common", 30, store="B")]
    if tie:
        rules.append(_coupon("local", 10))
    result = _plan(inputs, options=_options(rules, _rate("A", 0), _rate("B", 0)))
    expected = 170 if tie else 180
    assert result.personalized_goods_rub == result.total_rub == expected and result.complete
    assert result.goods_savings_rub == result.net_savings_rub == 210 - expected
    groups = {o.store_key: _applied(o) for o in result.selected}
    assert groups["B"] == {"common": 30} and groups["A"] == ({"local": 10} if tie else {})
    assert result.delivery.recommendation is None  # No full single baseline.
    no_fees = _plan(inputs, options={"profile": {}, "rules": rules})
    assert no_fees.personalized_goods_rub == expected and no_fees.total_rub is None


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-BASKET-PROMOTIONS.compatibility")
def test_an_optional_first_order_coupon_is_not_a_second_first_order():
    inputs = _inputs([_offer("milk", 110)], [_tea(price=100, store="B")])
    rules = [_coupon("a", 20, customer="first_order"), _coupon("b", 30, customer="first_order", store="B")]
    options = _options(rules, _rate("A", 5), _rate("B", 5))
    options["profile"] = {"first_order_eligible": {"globus": True}}
    result = _plan(inputs, options=options)
    assert result.complete and result.total_rub == 190 and result.personalized_goods_rub == 180
    assert [_applied(o) for o in result.selected] == [{}, {"b": 30}]


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-COMPARE-BASKET.delivery")
def test_the_fee_budget_applies_to_the_combined_order_not_the_cheapest_local_discounts():
    inputs = _inputs([_offer("milk", 110)], [_tea(price=100, store="B")])
    result = _plan(
        inputs,
        options=_options([_coupon("code", 30)], _rate("A", 40, free_from_rub=100), _rate("B", 40), max_extra_rub=40),
    )
    assert result.total_rub == 250 and result.personalized_goods_rub == 180
    assert result.delivery.budget_rejections == 1 and result.delivery.plans[0].extra_rub == 40
    assert not _applied(result.selected[0]) and result.complete


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-NO-FABRICATION")
def test_unpriced_discounted_assignment_does_not_hide_a_fully_priced_no_coupon_choice():
    inputs = _inputs([_offer("milk", 110)], [_tea(price=100)])
    result = _plan(inputs, options=_options([_coupon("code", 30)], _rate("A", None, free_from_rub=200)))
    assert result.total_rub == 210 and not _applied(result.selected[0])
    assert result.delivery.unpriced.goods_rub == 180 and result.delivery.unpriced.total_rub is None
    assert not result.complete and "unknown_fee" in result.gaps and result.delivery.recommendation is None
    assert result.net_savings_rub is None


@pytest.mark.req("R-COMPARE-CHECKOUT.budget", "R-COMPARE-CHECKOUT.delivery")
@pytest.mark.parametrize("unknown", [{"coupon_eligible": None}, {"confirmed": False}])
def test_unverified_coupon_is_not_counted_or_claimed_as_an_optimized_saving(unknown):
    inputs = _inputs([_offer("milk", 110)], [_tea(price=100)])
    result = _plan(inputs, options=_options([_coupon("maybe", 30, **unknown)], _rate("A", 0)))
    assert result.total_rub == 210 and not _applied(result.selected[0])
    assert not result.complete and "promotion_unverified" in result.gaps
    assert result.goods_savings_rub is result.net_savings_rub is result.delivery.recommendation is None
    denied = _plan(inputs, options=_options([_coupon("no", 30, coupon_eligible=False)], _rate("A", 0)))
    assert denied.complete and denied.total_rub == 210 and not _applied(denied.selected[0])


@pytest.mark.req("R-COMPARE-CHECKOUT.budget", "R-COMPARE-CHECKOUT.delivery")
def test_coupon_subset_budget_is_bounded_and_never_claims_an_optimum_when_cut_short():
    inputs = _inputs([_offer("x", 4600), _offer("y", 4700)], [_tea(price=400)])
    rules = [_coupon(f"r{i}", 2**i, stackability="stackable", spend_basis="regular") for i in range(12)]
    report = _plan(inputs, options=_options(rules, _rate("A", 2500, free_from_rub=4300)))
    assert not report.complete and {"promotion_limit", "search_limit"}.intersection(report.gaps)
    assert 0 < report.delivery.evaluated <= 4096
    assert report.goods_savings_rub is report.net_savings_rub is report.delivery.recommendation is None
    assert report.selected[0].goods_rub == report.delivery.plans[0].goods_rub


@pytest.mark.req("R-GROCERY-PRICING.profile", "R-COMPARE-CHECKOUT.shelf", "R-COMPARE-CHECKOUT.basket")
def test_existing_lavka_customer_blocks_a_contradictory_first_order_on_both_surfaces():
    item = _offer("one", 100, source="lavka")
    item.promotions = native_promotions(item, first_order_price_rub=50)
    inputs = _inputs([item], [_tea(source="lavka")])
    facts = {"first_order_eligible": {"lavka": True}, "existing_customer": {"lavka": True}}
    shelf = personalized_shelf(inputs[1][0], profile=ShopperProfile(**facts))
    assert shelf.personalized_price_rub == 100 and shelf.offers[0].applications[0].shopper_eligibility == "not_eligible"
    coupon = _coupon("first", 60, customer="first_order", source="lavka")
    result = _plan(inputs, options={"profile": facts, "rules": [coupon]})
    assert result.personalized_goods_rub == 150 and not _applied(result.selected[0])
    assert all(a.shopper_eligibility == "not_eligible" for a in result.selected[0].applications)
    separate = ShopperProfile(first_order_eligible={"lavka": True}, existing_customer={"globus": True})
    assert personalized_shelf(inputs[1][0], profile=separate).personalized_price_rub == 50


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-COMPARE-CHECKOUT.delivery")
def test_extra_pack_difference_is_explicitly_goods_only_not_an_estimate_of_added_delivery_cost():
    pair = {
        "promotion_id": "pair",
        "source": "globus",
        "store_key": "A",
        "confirmed": True,
        "kind": "multi_buy",
        "groups": [{"products": [{"product_id": "milk"}], "quantity": 2}],
        "bundle_price_rub": 160,
    }
    options = _options([pair], _rate("A", 100, free_from_rub=200))
    result = _plan(_inputs([_offer("milk", 100)], [_tea()]), options=options)
    (app,) = result.selected[0].applications
    assert result.total_rub == 250 and app.qualifying_total_rub == 210 and app.additional_spend_rub == 60
    assert "merchandise only" in result.explanation.lower() and "extra" in result.explanation.lower()
    assert "merchandise" in type(app).model_fields["additional_spend_rub"].description.lower()
    from compare_connector.basket_lines import BasketLine

    lines = [
        BasketLine(query="молоко", quantity=2, unit="package"),
        BasketLine(query="чай", quantity=1, unit="package"),
    ]
    larger = _plan(_inputs([_offer("milk", 100)], [_tea()], lines=lines), options=options)
    assert larger.total_rub == 210 and larger.total_rub - result.total_rub == -40


@pytest.mark.req("R-BASKET-PROMOTIONS.threshold", "R-COMPARE-CHECKOUT.delivery")
def test_optional_after_discount_coupon_cannot_skip_a_mandatory_compatible_pack_rate_to_meet_its_minimum():
    from compare_connector.basket_lines import BasketLine

    fixed = OfferPromotion(
        promotion_id="rate", kind="wholesale", min_qty=2, unit_price_rub=100, confirmed=True, stackability="stackable"
    )
    lines = [
        BasketLine(query="молоко", unit="package", quantity=2),
        BasketLine(query="чай", unit="package", quantity=1),
    ]
    inputs = _inputs([_offer("milk", 110, terms=(fixed,))], [_tea(price=50)], lines=lines)
    code = _coupon("post", 60, min_spend_rub=260, spend_basis="after_discounts", stackability="stackable")
    result = _plan(inputs, options=_options([code], _rate("A", 0)))
    # The quantity price (200 instead of 220) must settle before the 260 minimum, leaving only 250.
    assert result.personalized_goods_rub == result.total_rub == 250
    assert _applied(result.selected[0]) == {"rate": 20}
    at = _plan(inputs, options=_options([{**code, "min_spend_rub": 250}], _rate("A", 0)))
    assert at.total_rub == 190 and _applied(at.selected[0]) == {"rate": 20, "post": 60}


@pytest.mark.req("R-BASKET-PROMOTIONS.groups", "R-GROCERY-PRICING.offer")
def test_extra_spend_is_marked_goods_only_even_in_an_individual_pack_application():
    from compare_connector.grocery_pricing import price_offer

    tier = OfferPromotion(promotion_id="two", kind="multi_buy", unit_price_rub=80, min_qty=2, confirmed=True)
    price = price_offer(_offer("a", 100, terms=(tier,)), profile=ShopperProfile())
    (alternative,) = price.applications
    assert alternative.additional_spend_rub == 60 and "merchandise_only" in alternative.basis
