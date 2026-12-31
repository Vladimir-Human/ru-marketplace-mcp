"""Exercise checkout on aligned comparison models and real quote/eligibility/fee functions.

START_MODULE_CONTRACT
PURPOSE: Price all eligible SKU choices before selecting, independently of the everyday comparison.
SCOPE: Offline typed domain inputs; no account, location, network, clock, fake markup or fake solver.
DEPENDS: compare_connector.basket, basket_lines, checkout, checkout_context, freshness, models_output,
         grocery_pricing, promotion_rules; Pydantic; pytest; json.
LINKS: M-COMPARE-CHECKOUT; R-COMPARE-CHECKOUT.request; R-COMPARE-CHECKOUT.shelf; R-COMPARE-CHECKOUT.basket;
       R-COMPARE-CHECKOUT.delivery; R-COMPARE-CHECKOUT.budget; R-COMPARE-BASKET; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  _offer / _inputs: Retained adapter terms on actual typed offers, responses and ordinary baskets.
  test_*: Request privacy, alternative SKUs, price evidence, stock, branch scope, fees and search limits.
END_MODULE_MAP
"""

from __future__ import annotations

import json

import pytest
from compare_connector.basket import aggregate_basket
from compare_connector.basket_lines import BasketLine, BasketPlan
from compare_connector.freshness import FreshnessPolicy
from compare_connector.grocery_pricing import native_promotions
from compare_connector.models_output import CompareResponse, MarketOffer, OfferFreshness, SaleTerms
from compare_connector.promotion_rules import OfferPromotion, ShopperProfile
from pydantic import Field


class _Retained(MarketOffer):
    """Only the excluded adapter field, before its separate integration into MarketOffer."""

    promotions: tuple[OfferPromotion, ...] = Field(default=(), exclude=True)


def _offer(pid, price, *, title="молоко", store="A", source="globus", card=None, terms=(), **overrides):
    data = {
        "source": source,
        "store_key": store,
        "product_id": pid,
        "title": title,
        "price_rub": price,
        "in_stock": True,
        "sale_terms": SaleTerms(available=10),
    }
    offer = _Retained(**{**data, **overrides})
    offer.promotions = (*native_promotions(offer, card_price_rub=card), *terms)
    return offer


def _tea(pid="tea", price=50, **kwargs):
    return _offer(pid, price, title="чай", **kwargs)


def _inputs(*offers, queries=("молоко", "чай"), lines=None, complete=True, legacy=False, tiers=False):
    plan = (
        None
        if legacy
        else BasketPlan(
            items=lines or [BasketLine(query=q, quantity=1, unit="package") for q in queries],
            use_online_tiers=tiers,
        )
    )
    replies = []
    for query, alternatives in zip(queries, offers, strict=True):
        priced = [o for o in alternatives if o.price_rub is not None and o.in_stock is not False]
        winner = min(priced, key=lambda o: o.price_rub, default=None)
        replies.append(
            CompareResponse(
                query=query,
                complete=complete,
                offers=alternatives,
                total_offers=len(alternatives),
                cheapest_comparable=winner,
                cheapest=winner,
            )
        )
    sources = sorted({o.source for alternatives in offers for o in alternatives})
    basket = aggregate_basket(queries, replies, sources_queried=sources, plan=plan)
    return basket, replies, plan


def _plan(inputs, *, options=None, **kwargs):
    from compare_connector.checkout import plan_checkout
    from compare_connector.checkout_context import parse_checkout

    basket, replies, plan = inputs
    request = parse_checkout(options or {"profile": {}}, basket=True)
    return plan_checkout(basket, replies, request=request, plan=plan, **kwargs)


def _rate(store, fee, **terms):
    return {"source": "globus", "store_key": store, "fee_rub": fee, **terms}


def _spend(store, minimum, amount):
    return {
        "source": "globus",
        "store_key": store,
        "kind": "threshold",
        "promotion_id": "spend",
        "min_spend_rub": minimum,
        "discount_rub": amount,
        "confirmed": True,
    }


# START_BLOCK_REQUEST_AND_SHELF
@pytest.mark.req("R-COMPARE-CHECKOUT.request", "R-INPUT-TRUST")
def test_explicit_preflight_is_optional_and_has_no_implicit_discount_or_delivery_terms():
    from compare_connector.checkout_context import CheckoutRequest, parse_checkout

    assert parse_checkout(None, basket=False) is None
    assert parse_checkout(None, basket=True, sort_by="unit_price") is None
    shelf = parse_checkout({"profile": {}}, basket=False)
    assert isinstance(shelf, CheckoutRequest) and shelf.profile == ShopperProfile() and not shelf.rules
    assert shelf.delivery is None
    fees = parse_checkout({"delivery": {"rates": [_rate("A", 0)]}}, basket=True)
    assert fees.profile is None and fees.delivery.rates[0].fee_rub == 0
    assert parse_checkout(fees, basket=True) == fees


@pytest.mark.req("R-COMPARE-CHECKOUT.request", "R-INPUT-TRUST")
@pytest.mark.parametrize(
    ("request_data", "basket", "sort"),
    [
        ({}, True, "price"),
        ({"profile": True}, False, "price"),
        ({"profile": {"cookies": "private_ignored"}}, True, "price"),
        ({"profile": {"first_order_eligible": {"globus": 1}}}, True, "price"),
        ({"profile": {}, "extra": "private_ignored"}, True, "price"),
        ({"profile": {}, "delivery": {}}, False, "price"),
        ({"profile": {}, "rules": [_spend("A", 120, 70)]}, False, "price"),
        ({"rules": [_spend("A", 120, 70)]}, True, "price"),
        ({"profile": {}, "rules": [_spend("A", 120, 70)] * 2}, True, "price"),
        ({"profile": {}, "rules": [_spend("", 100, 10)]}, True, "price"),
        ({"delivery": {"rates": [_rate("A", "0")]}}, True, "price"),
        ({"delivery": {"max_stores": True}}, True, "price"),
        ({"delivery": {"rates": [_rate("A", 0, unknown="private_ignored")]}}, True, "price"),
        ({"profile": {}}, True, "unit_price"),
    ],
)
def test_invalid_request_rejected_without_echoing_input(request_data, basket, sort):
    from compare_connector.checkout_context import parse_checkout

    with pytest.raises(ValueError) as error:
        parse_checkout(request_data, basket=basket, sort_by=sort)
    assert "private_ignored" not in str(error.value)


@pytest.mark.req("R-COMPARE-CHECKOUT.shelf", "R-COMPARE-CONDITIONAL-PRICE.no-fabrication")
def test_shelf_changes_winner_only_for_eligible_member_without_reordering_the_response():
    from compare_connector.checkout import personalized_shelf

    plain = _offer("plain", 100)
    member = _offer("member", 120, card=70, variant_id="green")
    response = CompareResponse(
        query="молоко", offers=[plain, member], cheapest=plain, cheapest_comparable=plain, complete=True
    )
    before = response.model_copy(deep=True)
    buyer = ShopperProfile(loyalty_programs=["globus_card"], first_order_eligible={"other_private_store": True})
    result = personalized_shelf(response, profile=buyer)
    assert result.complete and result.standard_price_rub == 100 and result.personalized_price_rub == 70
    assert result.savings_rub == 30
    first = result.offers[0]
    assert (first.product_id, first.variant_id, first.standard_rank, first.personalized_rank) == (
        "member",
        "green",
        2,
        1,
    )
    assert (first.regular_price_rub, first.effective_price_rub, first.savings_rub) == (120, 70, 50)
    assert first.applications[0].applied and first.applications[0].met_conditions
    assert "other_private_store" not in result.model_dump_json()
    for credentials, eligibility in ((None, "unknown"), ([], "not_eligible")):
        denied = personalized_shelf(response, profile=ShopperProfile(loyalty_programs=credentials))
        assert denied.personalized_price_rub == 100 and denied.offers[0].product_id == "plain"
        explanation = denied.offers[1].applications[0]
        assert explanation.eligibility == eligibility and explanation.reasons and not explanation.applied
    assert response == before and response.cheapest_comparable is plain and member.price_rub == 120


@pytest.mark.req("R-COMPARE-CHECKOUT.shelf", "R-COMPARE-COMPARABLE-OUTLIER", "R-NO-FABRICATION")
def test_shelf_excludes_non_prices_unavailable_outliers_and_mismatched_quantities_before_member_ranking():
    from compare_connector.checkout import personalized_shelf

    valid = [_offer(str(i), i, title="молоко 1 л") for i in (100, 101, 102)]
    other = [
        _offer("outlier", 1),
        _offer("oos", 90, in_stock=False, card=3),
        _offer("foreign", 90, currency="cny"),
        _offer("only", None, price_kind="card", price_native=8),
        _offer("wrong", 90, card=6, title="молоко 2 л"),
    ]
    result = personalized_shelf(
        CompareResponse(query="молоко 1 л", offers=[*other, *valid], complete=True),
        profile=ShopperProfile(loyalty_programs=["globus_card"]),
    )
    assert [row.product_id for row in result.offers] == ["100", "101", "102"]


@pytest.mark.req("R-COMPARE-CHECKOUT.shelf", "R-COMPARE-CHECKOUT.basket")
def test_shelf_and_basket_reuse_the_requested_freshness_gate():
    from compare_connector.checkout import personalized_shelf

    fresh = OfferFreshness(status="fresh", price_status="fresh", stock_status="fresh")
    expired = OfferFreshness(status="expired")
    policy = FreshnessPolicy(require_fresh=True)
    inputs = _inputs(
        [_offer("expired", 60, card=5, freshness=expired), _offer("ok", 100, freshness=fresh)], [_tea(freshness=fresh)]
    )
    buyer = ShopperProfile(loyalty_programs=["globus_card"])
    shelf = personalized_shelf(inputs[1][0], profile=buyer, freshness=policy)
    assert shelf.personalized_price_rub == 100 and "freshness_excluded" in shelf.gaps
    checkout = _plan(inputs, options={"profile": buyer}, freshness=policy)
    assert checkout.personalized_goods_rub == 150 and "freshness_excluded" in checkout.gaps


# END_BLOCK_REQUEST_AND_SHELF


# START_BLOCK_GOODS
@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.store")
@pytest.mark.parametrize("legacy", [False, True])
def test_inside_one_store_reconsider_the_cheaper_eligible_sku_after_standard_ranking(legacy):
    inputs = _inputs(
        [_offer("plain", 100), _offer("card", 120, card=70), _offer("other", 95, store="B")],
        [_tea(), _tea("tea2", 50, store="B")],
        legacy=legacy,
    )
    ordinary, replies, _ = inputs
    before = ordinary.model_copy(deep=True), [r.model_copy(deep=True) for r in replies]
    assert ordinary.best_single_store_total_rub == 145
    result = _plan(inputs, options={"profile": {"loyalty_programs": ["globus_card"]}})
    assert result.complete and result.cost_status == "goods_only" and result.delivery is result.total_rub is None
    assert (result.standard_goods_rub, result.personalized_goods_rub, result.goods_savings_rub) == (145, 120, 25)
    assert result.net_savings_rub is None and "fees" in result.explanation
    shop = next(row for row in result.stores if row.store_key == "A")
    assert shop.complete_coverage and shop.standard.goods_rub == 150 and shop.personalized.goods_rub == 120
    assert shop.savings_rub == 30 and shop.personalized.base_goods_rub == 170
    assert shop.standard.lines[0].product_id == "plain" and shop.personalized.lines[0].product_id == "card"
    assert shop.personalized.lines[0].price_rub == 120 and shop.personalized.applications[0].discount_rub == 50
    assert before == (ordinary, replies)


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-BASKET.lines")
def test_whole_checkout_can_prefer_two_individually_dearer_skus_in_a_bundle():
    one, two = _offer("milk-bundle", 120), _tea("tea-bundle", 90)
    inputs = _inputs([_offer("plain", 100), one], [_tea("usual", 70), two])
    bundle = {
        "source": "globus",
        "store_key": "A",
        "promotion_id": "meal",
        "kind": "bundle",
        "confirmed": True,
        "groups": [{"products": [{"product_id": o.product_id}]} for o in (one, two)],
        "bundle_price_rub": 110,
    }
    result = _plan(inputs, options={"profile": {}, "rules": [bundle]})
    assert result.standard_goods_rub == 170 and result.personalized_goods_rub == 110
    chosen = result.selected[0]
    assert [(line.product_id, line.line_total_rub) for line in chosen.lines] == [
        ("milk-bundle", 120),
        ("tea-bundle", 90),
    ]
    assert chosen.applications[0].discount_rub == 100 and chosen.goods_rub == 110
    assert result.goods_savings_rub == 60


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-BASKET.lines")
def test_multiple_packs_keep_unit_conversion_surplus_mandatory_attributes_and_eligible_price():
    lines = [
        BasketLine(query="молоко", quantity=2, unit="l", required_attributes={"fat": "2.5%"}),
        BasketLine(query="чай", quantity=1, unit="package"),
    ]
    fitting = _offer("pack", 100, title="молоко 2,5%", sale_terms=SaleTerms(volume_ml=900, available=3))
    fitting.promotions = native_promotions(fitting, wholesale_price_rub=70, wholesale_min_qty=3)
    wrong = _offer("wrong", 40, title="молоко 3,2%", sale_terms=SaleTerms(volume_ml=1000, available=10))
    result = _plan(_inputs([fitting, wrong], [_tea()], lines=lines))
    assert (result.standard_goods_rub, result.personalized_goods_rub) == (350, 260)
    milk = result.selected[0].lines[0]
    assert milk.product_id == "pack" and (milk.sale_units, milk.purchased_quantity, milk.surplus) == (3, 2.7, 0.7)
    assert result.selected[0].applications[0].required_quantity == 3


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-BASKET.lines")
def test_reserve_shared_stock_per_checkout_instead_of_spending_the_only_pack_twice():
    one = _offer("only", 40, title="молоко запас", sale_terms=SaleTerms(available=1))
    result = _plan(_inputs([one, _offer("other", 80)], [one], queries=("молоко", "молоко запас")))
    assert result.personalized_goods_rub == 120 and result.standard_goods_rub == 120
    assert [item.product_id for item in result.selected[0].lines] == ["other", "only"]
    no_cart = _plan(_inputs([one], [one], queries=("молоко", "молоко запас")))
    assert no_cart.personalized_goods_rub is None and no_cart.goods_savings_rub is None
    assert not no_cart.complete and "stock_conflict" in no_cart.gaps


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-BASKET.store")
def test_partial_totals_never_become_full_or_borrow_another_branches_spend():
    inputs = _inputs([_offer("a", 100)], [_tea(store="B")])
    result = _plan(inputs, options={"profile": {}, "rules": [_spend("A", 140, 70)]})
    assert result.personalized_goods_rub == 150 and len(result.selected) == 2
    assert all(not row.complete_coverage and row.savings_rub is None for row in result.stores)
    assert not result.selected[0].applications[0].applied
    missing = _plan(_inputs([_offer("a", 100)], []))
    assert missing.standard_goods_rub is None and missing.personalized_goods_rub is None
    assert not missing.complete and "incomplete_items" in missing.gaps and not missing.selected


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-CHECKOUT.delivery")
def test_a_first_order_cannot_be_claimed_at_two_points_of_the_same_chain():
    deal = OfferPromotion(promotion_id="first", kind="first_order", unit_price_rub=10, confirmed=True)
    inputs = _inputs([_offer("a", 100, terms=(deal,))], [_tea("b", 100, store="B", terms=(deal,))])
    result = _plan(
        inputs,
        options={
            "profile": {"first_order_eligible": {"globus": True}},
            "delivery": {"rates": [_rate("A", 0), _rate("B", 0)]},
        },
    )
    assert result.standard_goods_rub == 200 and result.personalized_goods_rub is None
    assert not result.complete and "shared_entitlement" in result.gaps
    assert result.delivery.recommendation is None and not result.delivery.plans and result.net_savings_rub is None


# END_BLOCK_GOODS


# START_BLOCK_DELIVERY
@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-COMPARE-BASKET.delivery")
def test_member_price_opens_a_better_split_and_both_full_costs_are_explained():
    inputs = _inputs([_offer("plain", 100), _offer("loyal", 120, store="B", card=50)], [_tea(price=100)])
    result = _plan(
        inputs,
        options={
            "profile": {"loyalty_programs": ["globus_card"]},
            "delivery": {"rates": [_rate("A", 0), _rate("B", 15)]},
        },
    )
    assert result.complete and result.cost_status == "estimate"
    assert result.standard_delivery.recommendation == "single" and result.delivery.recommendation == "split"
    assert (result.standard_total_rub, result.total_rub, result.net_savings_rub) == (200, 165, 35)
    assert (result.standard_goods_rub, result.personalized_goods_rub, result.goods_savings_rub) == (200, 150, 50)
    assert result.delivery.plans[0].extra_rub == 15 and result.delivery.plans[0].net_savings_rub == 35
    assert {row.store_key for row in result.selected} == {"A", "B"}
    assert next(row for row in result.selected if row.store_key == "B").applications[0].applied
    assert "fees" in result.explanation and "estimate" in result.explanation


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery")
def test_lower_goods_subtotal_can_lose_free_delivery_and_net_savings_turn_negative():
    inputs = _inputs([_offer("milk", 100)], [_tea(price=100)])
    result = _plan(
        inputs,
        options={
            "profile": {},
            "rules": [_spend("A", 200, 10)],
            "delivery": {"rates": [_rate("A", 50, free_from_rub=200)]},
        },
    )
    assert result.goods_savings_rub == 10 and result.net_savings_rub == -40
    assert result.standard_total_rub == 200 and result.total_rub == 240
    assert result.delivery.plans[0].groups[0].fee_rub == 50


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery")
def test_choice_within_one_branch_uses_delivery_threshold_not_just_lowest_goods():
    inputs = _inputs([_offer("cheaper", 75), _offer("free", 90)], [_tea(price=30)])
    result = _plan(inputs, options={"delivery": {"rates": [_rate("A", 40, free_from_rub=120)]}})
    assert result.standard_goods_rub == 105 and result.total_rub == 120
    assert result.delivery.plans[0].goods_rub == 120 and result.selected[0].lines[0].product_id == "free"
    assert result.personalized_goods_rub is None and result.net_savings_rub is None


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery")
def test_global_fee_cap_keeps_nonminimal_local_alternative_for_other_branch():
    inputs = _inputs([_offer("minimum", 100), _offer("waiver", 150)], [_tea(price=100, store="B")])
    result = _plan(
        inputs,
        options={"delivery": {"rates": [_rate("A", 40, free_from_rub=150), _rate("B", 40)], "max_extra_rub": 40}},
    )
    assert result.delivery.budget_rejections == 1 and result.total_rub == 290
    assert result.selected[0].lines[0].product_id == "waiver" and result.delivery.plans[0].extra_rub == 40
    assert result.delivery.recommendation is None


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-COMPARE-BASKET.store")
def test_basket_wide_discount_is_rechecked_on_each_split_group():
    inputs = _inputs([_offer("one", 100), _offer("remote", 30, store="B")], [_tea(price=100)])
    result = _plan(
        inputs,
        options={"profile": {}, "rules": [_spend("A", 200, 60)], "delivery": {"rates": [_rate("A", 0), _rate("B", 0)]}},
    )
    assert [p.total_rub for p in result.delivery.plans] == [130, 140]
    assert not next(o for o in result.selected if o.store_key == "A").applications[0].applied
    assert result.delivery.plans[0].net_savings_rub == 10 and result.net_savings_rub == 0


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-NO-FABRICATION")
def test_unknown_fee_is_not_free_and_unknown_store_never_qualifies():
    missing = _plan(_inputs([_offer("a", 100)], [_tea()]), options={"delivery": {"rates": [_rate("A", None)]}})
    assert not missing.complete and missing.cost_status == "unpriced" and missing.total_rub is None
    assert missing.delivery.unpriced.goods_rub == 150 and missing.delivery.unpriced.total_rub is None
    assert not missing.delivery.plans and not missing.selected and "unknown_fee" in missing.gaps
    unlocated = _plan(_inputs([_offer("a", 100, store="")], [_tea(store="")]))
    assert not unlocated.complete and unlocated.personalized_goods_rub is None and "unknown_store" in unlocated.gaps


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-CHECKOUT.delivery")
@pytest.mark.parametrize("gap", ["partial_sources", "stock_unknown", "estimated_weight", "offers_omitted"])
def test_incomplete_evidence_is_visible_and_cannot_support_an_optimum_or_savings(gap):
    offer = _offer("item", 100, in_stock=None if gap == "stock_unknown" else True)
    if gap == "estimated_weight":
        offer.sale_terms = SaleTerms(basis="weighed_pack", step_kg=0.5, available=3)
    inputs = _inputs([offer], [_tea()], complete=gap != "partial_sources")
    if gap == "offers_omitted":
        inputs[1][0].total_offers = 2
    result = _plan(
        inputs, options={"profile": {}, "rules": [_spend("A", 150, 20)], "delivery": {"rates": [_rate("A", 10)]}}
    )
    assert not result.complete and result.cost_status == "partial" and gap in result.gaps
    assert result.net_savings_rub is None and result.goods_savings_rub is None
    assert not result.delivery.complete and result.delivery.recommendation is None
    if gap in ("stock_unknown", "estimated_weight"):
        assert result.total_rub == 160


# END_BLOCK_DELIVERY


# START_BLOCK_INTEGRITY_AND_BUDGET
@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-CHECKOUT.request")
def test_alignment_and_missing_retained_inputs_fail_closed():
    inputs = _inputs([_offer("one", 100)], [_tea()])
    basket, replies, plan = inputs
    with pytest.raises(ValueError):
        _plan((basket, replies[:1], plan))
    with pytest.raises(ValueError):
        _plan((basket, list(reversed(replies)), plan))
    with pytest.raises(ValueError):
        _plan((basket, replies, None))
    basket.warnings = ["info:basket_trimmed: trailing rows omitted"]
    with pytest.raises(ValueError):
        _plan(inputs)


@pytest.mark.req("R-COMPARE-CHECKOUT.budget", "R-INTERFACE-GUARDS.output-size")
def test_shelf_budget_keeps_both_price_facts_while_omitting_whole_rows():
    from compare_connector.checkout import personalized_shelf

    offers = [_offer(str(i), 100 + i, card=95) for i in range(60)]
    offers.append(_offer("last", 180, card=60))
    response = CompareResponse(query="молоко", complete=True, total_offers=len(offers), offers=offers)
    report = personalized_shelf(response, profile=ShopperProfile(loyalty_programs=["globus_card"]), limit=3500)
    assert len(json.dumps(report.model_dump(mode="json"), ensure_ascii=False)) <= 3500
    assert report.omitted == len(offers) - len(report.offers) > 0
    assert report.standard_price_rub == 100 and report.personalized_price_rub == 60
    assert report.offers[0].product_id == "last" and report.offers[0].standard_rank == 61
    assert len(response.offers) == len(offers)


@pytest.mark.req("R-COMPARE-CHECKOUT.budget", "R-INTERFACE-GUARDS.output-size")
def test_report_uses_bounded_whole_details_never_echoes_the_profile_or_private_source_notes():
    verbose = "молоко " + "я" * 22_000
    rows = [_offer(f"item{i}", 100 + i, title=verbose, store=str(i), card=80) for i in range(16)]
    inputs = _inputs(rows, [_tea(str(i), store=str(i)) for i in range(16)])
    inputs[1][0].warnings = ["private_source_note"]
    params = {
        "profile": {"loyalty_programs": ["globus_card"], "first_order_eligible": {"private_elsewhere": True}},
        "delivery": {"subscriptions": ["private_unused"], "rates": [_rate(str(i), 0) for i in range(16)]},
    }
    report = _plan(inputs, options=params, limit=6000)
    text = json.dumps(report.model_dump(mode="json"), ensure_ascii=False)
    assert len(text) <= 6000 and report.total_rub == 130 and "private_" not in text
    assert report.omitted_stores > 0 and "я" * 10 not in text
    assert report.delivery.plans[0].goods_rub == 130 and inputs[1][0].offers[0].title == verbose


@pytest.mark.req("R-COMPARE-CHECKOUT.budget", "R-COMPARE-CHECKOUT.delivery")
def test_bounded_search_surfaces_the_gap_and_seeds_the_profile_candidate():
    queries = tuple(f"продукт {i}" for i in range(10))
    alternatives = [[_offer(f"{i}-{n}", 100 + n, title=q) for n in range(4)] for i, q in enumerate(queries)]
    alternatives[0].append(_offer("loyal", 150, title=queries[0], card=50))
    inputs = _inputs(*alternatives, queries=queries)
    result = _plan(
        inputs, options={"profile": {"loyalty_programs": ["globus_card"]}, "delivery": {"rates": [_rate("A", 10)]}}
    )
    assert "search_limit" in result.gaps and not result.complete and result.delivery.recommendation is None
    assert result.delivery.evaluated <= 4096 and result.total_rub == 960
    assert result.selected[0].lines[0].product_id == "loyal"
    assert len(json.dumps(result.model_dump(mode="json"), ensure_ascii=False)) <= 40_000


# END_BLOCK_INTEGRITY_AND_BUDGET


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-COMPARE-CHECKOUT.request")
def test_subscription_delivery_rate_is_exact_and_not_inferred_from_a_payment_method():
    inputs = _inputs([_offer("a", 100)], [_tea()])
    fees = {"rates": [_rate("A", 50), _rate("A", 0, subscription="yandex_plus")]}
    member = _plan(inputs, options={"profile": {"subscriptions": ["yandex_plus"]}, "delivery": fees})
    assert (member.standard_total_rub, member.total_rub, member.net_savings_rub) == (200, 150, 50)
    assert member.stores[0].personalized_total_rub == 150 and member.stores[0].standard_total_rub == 200
    pay = _plan(inputs, options={"profile": {"payment_methods": ["yandex_pay"]}, "delivery": fees})
    assert pay.total_rub == 200 and pay.net_savings_rub == 0


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-BASKET.lines")
def test_accepted_online_tiers_and_profile_alternatives_do_not_compound():
    lines = [
        BasketLine(query="молоко", unit="package", quantity=3),
        BasketLine(query="чай", unit="package", quantity=1),
    ]
    tier = _offer("packs", 100, sale_terms=SaleTerms(available=5, online_tiers=((3, 80),)))
    inputs = _inputs([tier], [_tea()], lines=lines, tiers=True)
    plan = _plan(inputs, options={"profile": {}, "rules": [_spend("A", 250, 70)]})
    assert plan.standard_goods_rub == 290 and plan.personalized_goods_rub == 280
    assert plan.selected[0].applications[0].discount_rub == 70 and plan.goods_savings_rub == 10


# START_BLOCK_CROSS_CHECKS
@pytest.mark.req("R-COMPARE-CHECKOUT.shelf", "R-COMPARE-CHECKOUT.basket", "R-COMPARE-COMPARABLE-OUTLIER")
def test_age_shortlist_cannot_launder_an_outlier_by_removing_the_rest_of_the_pool():
    from compare_connector.checkout import personalized_shelf

    fresh = OfferFreshness(status="fresh", price_status="fresh", stock_status="fresh")
    stale = OfferFreshness(status="stale", price_status="stale")
    low = _offer("low", 5, freshness=fresh)
    rest = [_offer(str(i), i, freshness=stale) for i in (99, 100, 101)]
    inputs = _inputs([low, *rest], [_tea(freshness=fresh)])
    policy = FreshnessPolicy(require_fresh=True)
    shelf = personalized_shelf(inputs[1][0], profile=ShopperProfile(), freshness=policy)
    assert not shelf.offers and shelf.personalized_price_rub is None
    checkout = _plan(inputs, freshness=policy)
    assert not checkout.complete and checkout.personalized_goods_rub is None


@pytest.mark.req("R-COMPARE-CHECKOUT.request", "R-COMPARE-CHECKOUT.basket")
def test_same_words_do_not_authorize_a_different_quantity_plan():
    basket, responses, _ = _inputs([_offer("one", 100)], [_tea()])
    other = BasketPlan(items=[BasketLine(query=q, quantity=3, unit="package") for q in ("молоко", "чай")])
    with pytest.raises(ValueError):
        _plan((basket, responses, other))


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-CHECKOUT.budget")
def test_branch_cap_keeps_both_goods_seed_winners_and_labels_the_gap():
    stores = [str(i) for i in range(32)]
    milk = [_offer(str(i), 100 + i, store=shop) for i, shop in enumerate(stores)]
    milk.append(_offer("last", 150, store="zz", card=50))
    tea = [_tea(store=shop) for shop in [*stores, "zz"]]
    result = _plan(_inputs(milk, tea), options={"profile": {"loyalty_programs": ["globus_card"]}})
    assert not result.complete and "search_limit" in result.gaps
    assert result.personalized_goods_rub == 100 and result.standard_goods_rub == 150
    assert result.goods_savings_rub is None and result.selected[0].store_key == "zz"


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-CHECKOUT.request", "R-COMPARE-BASKET.lines")
def test_selected_alternative_exposes_pack_basis_and_does_not_replay_a_private_query_url():
    # These are inert data labels, not marketplace pages or usable tokens.
    offer = _offer(
        "a", 90, package_quantity=0.9, unit_price_unit="l", url="https://example.invalid/item?token=untrusted-label"
    )
    details = _plan(_inputs([offer], [_tea()]))
    line = details.selected[0].lines[0]
    assert line.url == "" and "untrusted-label" not in details.model_dump_json()
    assert line.package_quantity == 0.9 and line.unit_price_unit == "l"
    assert line.available_sale_units == 10 and line.regular_total_rub == 90


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-CHECKOUT.delivery")
def test_a_profile_may_not_count_stale_optional_observations_as_current():
    stale = OfferFreshness(status="stale", price_status="stale", stock_status="fresh")
    inputs = _inputs([_offer("old", 100, freshness=stale)], [_tea(freshness=stale)])
    report = _plan(inputs, options={"delivery": {"rates": [_rate("A", 0)]}}, freshness=FreshnessPolicy())
    assert report.total_rub == 150 and not report.complete and "freshness_unconfirmed" in report.gaps
    assert report.delivery.recommendation is None


# END_BLOCK_CROSS_CHECKS


@pytest.mark.req("R-COMPARE-CHECKOUT.request", "R-COMPARE-CHECKOUT.delivery")
def test_explicit_absence_of_membership_cannot_unlock_a_conflicting_delivery_tariff():
    from compare_connector.checkout_context import parse_checkout

    options = {
        "profile": {"subscriptions": []},
        "delivery": {"subscriptions": ["yandex_plus"], "rates": [_rate("A", 0, subscription="yandex_plus")]},
    }
    with pytest.raises(ValueError):
        parse_checkout(options, basket=True)


@pytest.mark.req("R-COMPARE-CHECKOUT.request", "R-COMPARE-BASKET.store")
def test_another_sources_same_named_products_do_not_match_the_requested_basket():
    basket, _, plan = _inputs([_offer("milk", 100)], [_tea()])
    _, other, _ = _inputs([_offer("milk", 60, source="lenta")], [_tea(source="lenta")])
    with pytest.raises(ValueError):
        _plan((basket, other, plan))
