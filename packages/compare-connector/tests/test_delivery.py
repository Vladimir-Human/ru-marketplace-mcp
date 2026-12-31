"""Delivery scenarios use the real basket aggregator and explicit domain prices, not marketplace replies.

START_MODULE_CONTRACT
PURPOSE: Compare complete, branch-specific checkout estimates without changing the item-only basket.
SCOPE: Offline domain inputs, charge rules and the promotion-pricing callback boundary only.
DEPENDS: pytest, Pydantic; compare_connector.basket, basket_lines, models_output, delivery, delivery_options.
LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.delivery; R-COMPARE-BASKET.store; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  _basket / _plan: Real quantity and legacy checkout choices plus supplied tariffs.
  test_*split* / test_*limits*: Non-greedy assignment, signed savings and honest search bounds.
  test_*rate* / test_*branch*: Thresholds, conditional prices, point identity and missing evidence.
  test_*promotion*: Reprice only the lines of the proposed order, before evaluating its fees.
END_MODULE_MAP
"""

from __future__ import annotations

import json

import pytest
from compare_connector.basket import BasketOfferRef, BasketResponse, aggregate_basket, fit_basket_response
from compare_connector.basket_lines import BasketLine, BasketPlan
from compare_connector.models_output import CompareResponse, MarketOffer
from pydantic import ValidationError


def _basket(*rows: tuple[str, str, list[float | None]], packs: int | None = None) -> BasketResponse:
    items = [
        "молоко",
        "яблоки",
        "сахар",
        "чай",
        "соль",
        "масло",
        "мука",
        "рис",
        "гречка",
        "макароны",
        "хлеб",
        "сыр",
        "яйца",
        "вода",
        "кофе",
    ][: len(rows[0][2])]
    replies = []
    for index, query in enumerate(items):
        offers = [
            MarketOffer(
                source=source,
                store_key=key,
                product_id=f"{key}/{index}",
                title=query,
                price_rub=prices[index],
                in_stock=True,
            )
            for source, key, prices in rows
            if prices[index] is not None
        ]
        winner = min(offers, key=lambda o: o.price_rub, default=None)
        replies.append(CompareResponse(query=query, complete=True, offers=offers, cheapest_comparable=winner))
    plan = None
    if packs is not None:
        plan = BasketPlan(items=[BasketLine(query=q, quantity=packs, unit="package") for q in items])
    return aggregate_basket(items, replies, sources_queried=[source for source, _, _ in rows], plan=plan)


def _rate(key, fee, *, source="yandex_eda", **terms):
    return {"source": source, "store_key": key, "fee_rub": fee, **terms}


def _plan(basket, *rates, group_total=None, **settings):
    from compare_connector.delivery import plan_delivery
    from compare_connector.delivery_options import DeliveryOptions

    options = DeliveryOptions.model_validate({"rates": list(rates), **settings})
    return plan_delivery(basket, options, group_total=group_total)


# START_BLOCK_RANKING
@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.math")
def test_fees_reverse_the_item_only_split_and_keep_the_counterfactual():
    basket = _basket(
        ("yandex_eda", "A", [1500, 1500]),
        ("yandex_eda", "B", [1300, None]),
        ("yandex_eda", "C", [None, 1300]),
    )
    assert (basket.best_single_store_total_rub, basket.split_basket_total_rub, basket.split_savings_rub) == (
        3000,
        2600,
        400,
    )
    before = basket.model_dump()
    result = _plan(basket, _rate("A", 0), _rate("B", 250), _rate("C", 300))
    assert result.complete and result.recommendation == "single" and "fees" in result.explanation
    # A+B is the lower delivered split. B+C is the misleading 400 RUB item-only saving in #393.
    assert [(p.goods_rub, p.extra_rub, p.total_rub) for p in result.plans] == [
        (3000, 0, 3000),
        (2800, 250, 3050),
        (2600, 550, 3150),
    ]
    split = result.plans[-1]
    assert (split.goods_savings_rub, split.net_savings_rub) == (400, -150)
    assert [(g.store_key, g.lines) for g in split.groups] == [("B", [1]), ("C", [2])]
    assert basket.model_dump() == before


@pytest.mark.req("R-COMPARE-BASKET.delivery")
def test_only_strict_split_savings_beat_the_lowest_delivered_single():
    basket = _basket(("yandex_eda", "A", [100, 100]), ("yandex_eda", "B", [80, 130]))
    assert basket.best_single_store_total_rub == 200
    # B is the better single after fees. A+B at exactly 210 does not justify a second order.
    tied = _plan(basket, _rate("A", 30), _rate("B", 0))
    assert tied.recommendation == "single"
    assert tied.plans[0].groups[0].store_key == "B"
    assert [p.total_rub for p in tied.plans] == [210, 210]
    assert tied.plans[1].net_savings_rub == 0
    lower = _plan(basket, _rate("A", 29.99), _rate("B", 0))
    assert lower.recommendation == "split" and lower.plans[0].net_savings_rub == 0.01


@pytest.mark.req("R-COMPARE-BASKET.delivery")
@pytest.mark.parametrize("minimum", [0, 141])
def test_non_greedy_split_can_meet_the_minimum_or_avoid_a_fee(minimum):
    # Buying the second item for one rouble more at A beats the greedy allocation or makes it feasible.
    basket = _basket(("yandex_eda", "A", [60, 81, None]), ("yandex_eda", "B", [None, 80, 80]))
    assert basket.split_basket_total_rub == 220
    result = _plan(basket, _rate("A", 40, min_order_rub=minimum, free_from_rub=141), _rate("B", 0))
    assert result.complete and result.recommendation is None  # No single-store baseline.
    assert result.minimum_rejections == int(minimum > 0)
    first = result.plans[0]
    assert first.total_rub == 221 and first.net_savings_rub is None
    assert [(g.store_key, g.lines, g.goods_rub, g.fee_rub) for g in first.groups] == [
        ("A", [1, 2], 141, 0),
        ("B", [3], 80, 0),
    ]


@pytest.mark.req("R-COMPARE-BASKET.delivery")
def test_one_two_three_store_limits_and_total_fee_cap():
    basket = _basket(
        ("yandex_eda", "A", [120, 120, 120]),
        ("yandex_eda", "B", [100, None, None]),
        ("yandex_eda", "C", [None, 90, None]),
        ("yandex_eda", "D", [None, None, 80]),
    )
    rates = [_rate("A", 0), _rate("B", 1), _rate("C", 2), _rate("D", 0, service_fee_rub=2, other_fee_rub=1)]
    result = _plan(basket, *rates)
    assert result.complete and result.recommendation == "split"
    assert [(len(p.groups), p.total_rub) for p in result.plans] == [(3, 276), (2, 323), (1, 360)]
    assert (result.plans[0].goods_savings_rub, result.plans[0].net_savings_rub) == (90, 84)
    assert _plan(basket, *rates, max_stores=2).plans[0].total_rub == 323
    assert _plan(basket, *rates, max_stores=1).plans[0].total_rub == 360
    capped = _plan(basket, *rates, max_extra_rub=5)
    assert capped.budget_rejections == 1 and capped.plans[0].total_rub == 295
    assert _plan(basket, *rates, max_extra_rub=0).plans[0].total_rub == 360


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-INTERFACE-GUARDS.output-size")
def test_large_assignment_space_hits_explicit_limits_not_a_false_optimum():
    basket = _basket(*(("yandex_eda", key, [100] * 15) for key in "ABC"))
    report = _plan(basket, *(_rate(key, 20) for key in "ABC"))
    assert not report.complete and report.recommendation is None and "search_limit" in report.gaps
    assert 3 < report.evaluated <= 20_000
    assert {len(p.groups) for p in report.plans} == {1, 2, 3}
    assert len(json.dumps(report.model_dump(mode="json"), ensure_ascii=False)) < 10_000


# END_BLOCK_RANKING


# START_BLOCK_TARIFFS
@pytest.mark.req("R-COMPARE-BASKET.delivery")
@pytest.mark.parametrize(("second", "expected_fee", "small_fee", "total"), [(19.99, 12, 5, 51.99), (20, 0, 0, 35)])
def test_rate_thresholds_are_inclusive_and_only_waive_the_delivery_fee(second, expected_fee, small_fee, total):
    basket = _basket(("yandex_eda", "A", [10, second]))
    rate = _rate(
        "A",
        12,
        min_order_rub=29.99,
        free_from_rub=30,
        small_order_below_rub=30,
        small_order_fee_rub=5,
        service_fee_rub=3,
        other_fee_rub=2,
    )
    group = _plan(basket, rate).plans[0].groups[0]
    assert group.fee_rub == expected_fee and group.small_order_fee_rub == small_fee
    assert group.total_rub == total and group.provenance == "manual"
    below = _plan(_basket(("yandex_eda", "A", [10, 19.98])), rate)
    assert below.minimum_rejections == 1 and below.plans == [] and below.recommendation is None


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-NO-FABRICATION")
def test_conditional_rates_need_exact_method_slot_and_membership():
    basket = _basket(("yandex_eda", "A", [80, 20]))
    slot = "10:00-12:00"
    rates = [
        _rate("A", 100),
        _rate("A", 90, time_slot=slot, provenance="estimate"),
        _rate("A", 10, time_slot=slot, subscription="plus", provenance="confirmed"),
        _rate("A", 20, method="pickup"),
    ]
    assert _plan(basket, *rates).plans[0].total_rub == 200
    assert _plan(basket, *rates, method="pickup").plans[0].total_rub == 120
    assert _plan(basket, *rates, method="either").plans[0].groups[0].method == "pickup"
    timed = _plan(basket, *rates, time_slot=slot, subscriptions=["other"]).plans[0].groups[0]
    assert (timed.fee_rub, timed.provenance, timed.time_slot) == (90, "estimate", slot)
    member = _plan(basket, *rates, time_slot=slot, subscriptions=["plus"]).plans[0].groups[0]
    assert (member.fee_rub, member.provenance, member.subscription) == (10, "confirmed", "plus")
    missing = _plan(basket, *rates, time_slot="15:00-17:00", subscriptions=["plus"])
    assert not missing.complete and missing.unpriced.total_rub is None and not missing.plans


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "rate", [_rate("A", None), _rate("A", 0, service_fee_rub=None), _rate("A", 0, other_fee_rub=None)]
)
def test_unknown_rate_or_mandatory_fee_is_not_free_even_under_a_zero_budget(rate):
    basket = _basket(("yandex_eda", "A", [80, 20]))
    report = _plan(basket, rate, max_extra_rub=0)
    assert not report.complete and report.recommendation is None and report.plans == []
    assert report.unpriced.extra_rub is report.unpriced.total_rub is None
    assert report.unpriced.goods_rub == 100 and report.unpriced.groups[0].provenance == "unknown"


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-SCHEMA-LIMITS")
@pytest.mark.parametrize(
    "bad",
    [{"max_stores": v} for v in [False, "2", 0, 4]]
    + [
        {"max_extra_rub": -1},
        {"max_extra_rub": True},
        {"method": "any"},
        {"time_slot": " "},
        {"unrecognized": 1},
        {"rates": [_rate("A", 0), _rate("A", 1)]},
        {"rates": [_rate(str(i), 0) for i in range(65)]},
        {"rates": [_rate("", 0)]},
        {"rates": [_rate(" ", 0)]},
        {"rates": [_rate("A", 0, source="")]},
        {"rates": [_rate("A", 1, typo=2)]},
        {"rates": [_rate("A", 1, small_order_fee_rub=20)]},
        {"rates": [_rate("A", 1, small_order_below_rub=50)]},
        {"rates": [_rate("A", 1, min_order_rub=-1)]},
        {"rates": [_rate("A", 1, free_from_rub="50")]},
        {"rates": [_rate("A", 1, provenance="unknown")]},
    ]
    + [{"rates": [_rate("A", fee)]} for fee in [False, "10", -1, 0.001, float("nan"), float("inf")]],
)
def test_strict_rate_inputs(bad):
    from compare_connector.delivery_options import DeliveryOptions

    with pytest.raises(ValidationError):
        DeliveryOptions.model_validate(bad)


# END_BLOCK_TARIFFS


# START_BLOCK_COVERAGE
@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.store", "R-NO-FABRICATION")
def test_rate_and_minimum_do_not_cross_branches_or_sources():
    basket = _basket(("yandex_eda", "branch_a", [50, None]), ("yandex_eda", "branch_b", [None, 30]))
    rate_a = _rate("branch_a", 15, free_from_rub=70)
    wrong_source = _rate("branch_b", 0, source="metro")
    partial = _plan(basket, rate_a, wrong_source)
    assert not partial.complete and "unknown_fee" in partial.gaps and not partial.plans
    assert partial.unpriced.total_rub is None and partial.unpriced.goods_rub == 80
    assert [(g.store_key, g.fee_rub, g.provenance) for g in partial.unpriced.groups] == [
        ("branch_a", 15, "manual"),
        ("branch_b", None, "unknown"),
    ]
    rate_b = _rate("branch_b", 5)
    assert not _plan(basket, rate_a, rate_b, max_stores=1).plans
    assert not _plan(basket, rate_a, _rate("branch_b", 5, min_order_rub=40)).plans
    full = _plan(basket, rate_a, rate_b)
    assert full.complete and full.recommendation is None and full.plans[0].total_rub == 100


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.store")
@pytest.mark.parametrize("source", ["yandex_eda", "metro"])
def test_branch_with_no_point_is_not_a_checkout_or_silent_coverage(source):
    basket = _basket((source, "", [60, 40]), (source, "known", [65, 55]))
    report = _plan(basket, _rate("known", 30, source=source))
    assert [p.total_rub for p in report.plans] == [150]
    assert not report.complete and report.recommendation is None and "unknown_store" in report.gaps


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.store")
def test_partial_sources_unmatched_or_unrated_branches_do_not_prove_a_winner():
    basket = _basket(("metro", "A", [100, 100]), ("metro", "B", [80, None]))
    rate = _rate("A", 0, source="metro")
    report = _plan(basket, rate)
    assert not report.complete and report.recommendation is None and report.plans[0].total_rub == 200
    assert report.unpriced.goods_rub == 180 and report.unpriced.total_rub is None
    basket.complete = False
    partial = _plan(basket, rate, _rate("B", 1, source="metro"))
    assert partial.plans[0].total_rub == 181 and partial.recommendation is None
    assert not partial.complete and "partial_sources" in partial.gaps
    unmatched = _plan(_basket(("metro", "A", [100, None])), rate)
    assert not unmatched.complete and not unmatched.plans and unmatched.recommendation is None


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.store")
@pytest.mark.parametrize("corruption", ["store_key", "source", "price", "out_of_stock"])
def test_branch_cannot_charge_a_conflicting_or_unavailable_offer(corruption):
    basket = _basket(("metro", "A", [100, 50]), packs=2)
    row = basket.single_store_totals[0]
    offer = row.item_offers["молоко"]
    if corruption == "price":
        row.item_prices_rub["молоко"] = 1
    elif corruption == "out_of_stock":
        offer.in_stock = False
    else:
        setattr(offer, corruption, "elsewhere")
    result = _plan(basket, _rate("A", 0, source="metro"))
    assert not result.complete and not result.plans and result.recommendation is None


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.store")
def test_never_plan_from_trimmed_rows_or_incomparable_unit_prices():
    basket = _basket(("yandex_eda", "A", [100, 50]), packs=2)
    trimmed = fit_basket_response(basket, limit=1000)
    assert any(w.startswith("info:basket_trimmed:") for w in trimmed.warnings)
    basket.sort_by = "unit_price"
    for invalid in (trimmed, basket):
        report = _plan(invalid, _rate("A", 0))
        assert not report.complete and not report.plans and report.recommendation is None


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-NO-FABRICATION")
def test_unpriced_method_is_visible_beside_a_priced_alternative():
    basket = _basket(("yandex_eda", "A", [100, 50]))
    report = _plan(basket, _rate("A", None), _rate("A", 25, method="pickup"), method="either")
    assert [p.total_rub for p in report.plans] == [175]
    assert not report.complete and report.recommendation is None
    assert report.unpriced is not None and report.unpriced.groups[0].method == "delivery"
    assert report.unpriced.groups[0].fee_rub is None and report.unpriced.total_rub is None


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-NO-FABRICATION")
def test_legacy_branch_price_cannot_overrule_a_known_out_of_stock_winner():
    basket = _basket(("metro", "A", [100, 50]), ("metro", "B", [120, 55]))
    # String baskets keep the winner on the item but no copies of the refs in their store rows.
    assert basket.items[0].best_offer.store_key == "A" and not basket.single_store_totals[0].item_offers
    basket.items[0].best_offer.in_stock = False
    report = _plan(basket, _rate("A", 0, source="metro"), _rate("B", 0, source="metro"))
    assert not report.complete and report.recommendation is None
    assert [p.total_rub for p in report.plans] == [170, 175]
    assert all(g.store_key != "A" or 1 not in g.lines for p in report.plans for g in p.groups)


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-NO-FABRICATION")
def test_sub_kopeck_goods_do_not_round_up_to_qualify_for_a_free_delivery():
    basket = _basket(("metro", "A", [50, 49.999]))
    result = _plan(basket, _rate("A", 50, source="metro", free_from_rub=100))
    assert not result.complete and not result.plans and result.recommendation is None


# END_BLOCK_COVERAGE


# START_BLOCK_PROMOTIONS
@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.lines")
def test_group_promotion_changes_free_threshold_on_real_quantity_quotes():
    basket = _basket(("yandex_eda", "A", [60, 40]), ("yandex_eda", "B", [None, 20]), packs=2)
    before = basket.model_dump()
    seen = []

    # Stand-in pricing policy at the optional callback boundary: 20 RUB off this two-line order only.
    def price(offers: dict[str, BasketOfferRef]) -> float:
        assert len({(o.source, o.store_key) for o in offers.values()}) == 1
        seen.append((next(iter(offers.values())).store_key, tuple(offers)))
        return sum(o.checkout_rub for o in offers.values()) - (20 if len(offers) == 2 else 0)

    rates = [_rate("A", 35, free_from_rub=200), _rate("B", 0)]
    assert _plan(basket, *rates).plans[-1].total_rub == 200
    result = _plan(basket, *rates, group_total=price)
    assert sorted(seen) == [("A", ("молоко",)), ("A", ("молоко", "яблоки")), ("B", ("яблоки",))]
    assert [(p.goods_rub, p.extra_rub, p.total_rub) for p in result.plans] == [(160, 35, 195), (180, 35, 215)]
    assert result.recommendation == "split" and result.plans[0].net_savings_rub == 20
    assert basket.model_dump() == before


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-NO-FABRICATION")
@pytest.mark.parametrize("bad_total", [None, False, -1, float("nan"), float("inf")])
def test_unpriced_promotion_group_is_not_a_free_order_or_a_regular_quote(bad_total):
    basket = _basket(("metro", "A", [60, 40]), packs=2)
    result = _plan(basket, _rate("A", 0, source="metro"), group_total=lambda _: bad_total)
    assert not result.complete and not result.plans and result.recommendation is None


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-NO-FABRICATION")
def test_promotion_callback_never_receives_synthetic_legacy_offers():
    basket = _basket(("metro", "A", [60, 40]))
    assert not basket.single_store_totals[0].item_offers
    result = _plan(basket, _rate("A", 0, source="metro"), group_total=lambda _: pytest.fail("no offer refs"))
    assert not result.complete and not result.plans and result.recommendation is None


# END_BLOCK_PROMOTIONS
