"""Checkout fallbacks use the priced selection, not the cheaper merchandise rows.

START_MODULE_CONTRACT
PURPOSE: Bind human-readable checkout details to the same typed quote as the server response.
SCOPE: Pure pricing and export calls on local domain inputs, plus malformed dictionary replays.
DEPENDS: test_checkout helpers, compare_connector checkout, grocery_pricing, models_output, export, pytest, json.
LINKS: M-COMPARE-EXPORT; R-COMPARE-EXPORT.basket-formats; R-COMPARE-CHECKOUT.delivery; R-DSH-SHOPPING.
       M-CHECKOUT-EXPORT; R-BASKET-PROMOTIONS.compatibility.
       R-COMPARE-EXPORT.compare-formats; R-COMPARE-CHECKOUT.shelf.
KEYWORDS: quantity tier, replacement, discount basis, kopeck.
END_MODULE_CONTRACT
START_MODULE_MAP
  _item / _basket: Actual offer, quantity, promotion and tariff logic with controlled prices.
  _tier_basket / test_*tier*: Distinguish quoted totals, replacement discounts and actual savings.
  test_*selection* / test_*split*: Follow exact line, point, SKU, price evidence and discount scope.
  test_*partial* / test_*unpriced* / test_*tampered*: Withhold unsupported claims and private fields.
  test_personalized_*: Preserve both shelf ranks even without a store, but reject unsafe identifiers.
END_MODULE_MAP
"""

import json

import pytest
from compare_connector.basket_lines import BasketLine
from compare_connector.checkout import personalized_shelf
from compare_connector.export import (
    format_basket_csv,
    format_basket_markdown,
    format_basket_table,
    format_compare_csv,
    format_compare_markdown,
    format_compare_table,
)
from compare_connector.grocery_pricing import native_promotions
from compare_connector.models_output import MarketOffer, OfferFreshness, SaleTerms
from compare_connector.promotion_rules import ShopperProfile

from .test_checkout import _inputs, _offer, _plan, _rate, _spend, _tea
from .test_checkout_discounts import _coupon, _options

BASKET_TEXT = (format_basket_markdown, format_basket_table)


def _item(sku, price, *, store="A", title="молоко", ml=None, **facts):
    return MarketOffer(
        source="globus",
        store_key=store,
        product_id=sku,
        title=title,
        price_rub=price,
        in_stock=True,
        sale_terms=SaleTerms(available=10, volume_ml=ml),
        **facts,
    )


def _basket(milk, tea, options, **kwargs):
    inputs = _inputs(milk, [_item("tea", tea, title="чай")], **kwargs)
    basket = inputs[0]
    basket.checkout = _plan(inputs, options=options)
    return basket


def _tier_basket(source, store, *, tiers=True, discount=70, delivery=False):
    lines = [
        BasketLine(query="молоко", unit="package", quantity=3),
        BasketLine(query="чай", unit="package", quantity=1),
    ]
    terms = SaleTerms(available=5, online_tiers=((3, 80),))
    milk = _offer("packs", 100, source=source, store=store, sale_terms=terms)
    inputs = _inputs([milk], [_tea(source=source, store=store)], lines=lines, tiers=tiers)
    options = {"profile": {}, "rules": [{**_spend(store, 250, discount), "source": source}]}
    if delivery:
        options["delivery"] = {"rates": [_rate(store, 5, source=source)]}
    basket = inputs[0]
    basket.checkout = _plan(inputs, options=options)
    return basket


def _threshold():
    checked = OfferFreshness(
        data_origin="product_card",
        price_verified=True,
        stock_verified=False,
        verification_status="card_verified",
        price_status="fresh",
        stock_status="unknown",
        fetched_at="2026-12-01T08:22:00Z",
    )
    cheaper = _item("shelf-only", 75, title="молоко витрина", freshness=OfferFreshness(data_origin="cache"))
    waiver = _item("chosen-900", 90, variant_id="whole", ml=900, freshness=checked)
    rate = _rate("A", 40, min_order_rub=95, free_from_rub=120)
    return _basket([cheaper, waiver], 30, {"delivery": {"rates": [rate]}})


def _member_split():
    milk = _item("b-milk", 120, store="B", variant_id="750ml", ml=750)
    milk.promotions = native_promotions(milk, card_price_rub=50)
    second = _rate(
        "B",
        5,
        provenance="estimate",
        service_fee_rub=2,
        small_order_below_rub=60,
        small_order_fee_rub=3,
        other_fee_rub=5,
    )
    return _basket(
        [_item("a-milk", 100), milk],
        100,
        {"profile": {"loyalty_programs": ["globus_card"]}, "delivery": {"rates": [_rate("A", 0), second]}},
    )


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-CHECKOUT.delivery", "R-COMPARE-BASKET.freshness")
@pytest.mark.parametrize("render", BASKET_TEXT)
def test_selection_keeps_its_own_sku_pack_price_evidence_and_minimum(render):
    basket = _threshold()
    assert basket.split_basket_total_rub == 105 and basket.checkout.total_rub == 120
    wire = basket.model_dump(mode="json")
    text = render(basket)
    assert "Selected checkout" in text and "Total with fees: 120 ₽" in text and "Recommendation: single" in text
    assert "105 ₽" not in text and "75 ₽" not in text and "витрина" not in text and "cache" not in text
    assert all(value in text for value in ("globus:A", "chosen-900", "whole", "0.9 l", "90 ₽", "Minimum: 95 ₽"))
    assert "Delivery (manual): 0 ₽" in text and "product_card" in text and "2026-12-01T08:22:00Z" in text
    assert "price verified: yes" in text and "stock verified: no" in text and "stock age: unknown" in text
    assert render(wire) == text and basket.model_dump(mode="json") == wire
    original = {**wire, "checkout": None}
    assert "105 ₽" in render(original) and "Selected checkout" not in render(original)
    assert format_basket_csv(basket) == format_basket_csv(original)


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-CHECKOUT.delivery", "R-COMPARE-BASKET.store")
def test_split_joins_groups_by_exact_assignment_not_by_array_order():
    basket = _member_split()
    assert [order.lines[0].line for order in basket.checkout.selected] == [2, 1]
    assert basket.checkout.total_rub == 165 and basket.checkout.delivery.recommendation == "split"
    wire = basket.model_dump(mode="json")
    wire["checkout"]["delivery"]["plans"][0]["groups"].reverse()
    for render in BASKET_TEXT:
        text = render(wire)
        assert "Recommendation: split" in text and "Total with fees: 165 ₽" in text
        assert "Saving vs standard checkout: 35 ₽" in text and "Fees: 15 ₽" in text
        assert "a-milk" not in text and "globus_card" not in text
        milk = next(row for row in text.splitlines() if "b-milk" in row)
        assert "globus:B" in milk and "750ml" in milk and "120 ₽" in milk and "50 ₽" not in milk
        assert text.index("b-milk") < text.index("tea")
        b = text.split("globus:B · lines 1")[1]
        assert "Before discounts: 120 ₽" in b and "Applied loyalty: −70 ₽" in b and "Subtotal: 50 ₽" in b
        assert all(
            part in b
            for part in (
                "Delivery (estimate): 5 ₽",
                "Service: 2 ₽",
                "Small order: 3 ₽",
                "Other: 5 ₽",
                "Order total: 65 ₽",
            )
        )


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-CHECKOUT.basket", "R-BASKET-PROMOTIONS.groups")
def test_goods_only_selection_preserves_rounded_pack_quote_without_inventing_fees():
    milk = _item("three-packs", 100, ml=900)
    milk.promotions = native_promotions(milk, wholesale_price_rub=70, wholesale_min_qty=3)
    lines = [BasketLine(query="молоко", quantity=2, unit="l"), BasketLine(query="чай", quantity=1, unit="package")]
    basket = _basket([milk], 50, {"profile": {}}, lines=lines)
    assert basket.checkout.personalized_goods_rub == 260 and basket.checkout.total_rub is None
    for render in BASKET_TEXT:
        text = render(basket)
        assert "Goods: 260 ₽" in text and "Delivery and fees: —" in text and "Total with fees" not in text
        assert "requested 2 l" in text and "purchased 2.7 l" in text and "surplus 0.7 l" in text
        assert "3 sale units" in text and "Applied wholesale: −90 ₽" in text and "300 ₽" in text


# START_BLOCK_QUANTITY_TIERS
@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-CHECKOUT.delivery", "R-BASKET-PROMOTIONS.compatibility")
@pytest.mark.parametrize("render", BASKET_TEXT)
@pytest.mark.parametrize(
    ("source", "store", "delivery"), [("globus", "A", False), ("metro", "10", False), ("metro", "10", True)]
)
def test_tier_replacement_quotes_regular_lines_and_saves_only_the_difference(render, source, store, delivery):
    ordinary = render(_tier_basket(source, store, tiers=False))
    assert "Before discounts: 350 ₽" in ordinary and "Subtotal: 280 ₽" in ordinary
    retained = render(_tier_basket(source, store, discount=60))
    assert "Before discounts: 290 ₽" in retained and "Subtotal: 290 ₽" in retained and "Applied" not in retained

    basket = _tier_basket(source, store, delivery=delivery)
    wire = json.loads(basket.model_dump_json())
    report = wire["checkout"]
    assert (report["standard_goods_rub"], report["personalized_goods_rub"], report["goods_savings_rub"]) == (
        290,
        280,
        10,
    )
    order = report["selected"][0]
    assert order["base_goods_rub"] == 290 and order["lines"][0]["quoted_min_qty"] == 3
    text = render(basket)
    assert render(wire) == text
    assert "Before discounts: 350 ₽" in text and "Before discounts: 290 ₽" not in text
    assert "Applied threshold: −70 ₽" in text and "Subtotal: 280 ₽" in text
    assert "Line: 300 ₽" in next(row for row in text.splitlines() if "packs" in row)
    if delivery:
        assert "Total with fees: 285 ₽" in text and "Saving vs standard checkout: 10 ₽" in text
    else:
        assert "Goods: 280 ₽" in text and "Standard goods: 290 ₽" in text and "Saving vs standard goods: 10 ₽" in text


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-CHECKOUT.delivery", "R-BASKET-PROMOTIONS.compatibility")
def test_tampered_tier_receipt_cannot_stack_or_change_the_saving():
    basket = _tier_basket("metro", "10")
    # Even a matching subtotal and saving cannot authorize subtracting 70 from the 290 tier quote.
    for total, saving, regular in ((220, 70, 300), (220, 70, 240), (279.99, 10.01, 300), (280, 70, 300)):
        wire = basket.model_dump(mode="json")
        report = wire["checkout"]
        report.update(personalized_goods_rub=total, goods_savings_rub=saving)
        order = report["selected"][0]
        order["goods_rub"] = total
        order["lines"][0]["regular_total_rub"] = regular
        for render in BASKET_TEXT:
            assert "Checkout unavailable" in render(wire)


# END_BLOCK_QUANTITY_TIERS


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-CHECKOUT.delivery")
def test_only_applied_group_reductions_and_signed_net_saving_are_quoted():
    rules = [_coupon("larger", 30), _coupon("smaller", 10)]
    rate = _rate("A", 50, free_from_rub=200)
    chosen = _basket([_item("milk", 110)], 100, _options(rules, rate))
    loss = _basket([_item("milk", 100)], 100, _options([_spend("A", 200, 10)], rate))
    assert chosen.checkout.personalized_goods_rub == 180 and chosen.checkout.total_rub == 200
    assert loss.checkout.net_savings_rub == -40
    for render in BASKET_TEXT:
        text = render(chosen)
        assert "Applied coupon: −10 ₽" in text and "−30 ₽" not in text and "180 ₽" not in text
        assert "Total with fees: 200 ₽" in text and "larger" not in text and "smaller" not in text
        assert "Saving vs standard checkout: −40 ₽" in render(loss)


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-CHECKOUT.delivery", "R-NO-FABRICATION")
def test_unpriced_branch_is_not_free_or_a_selected_order():
    basket = _basket([_item("milk", 100)], 50, {"delivery": {"rates": [_rate("A", None)]}})
    assert not basket.checkout.selected and basket.checkout.delivery.unpriced.goods_rub == 150
    for render in BASKET_TEXT:
        text = render(basket)
        assert "Checkout unavailable" in text and "Unpriced" in text and "globus:A" in text
        assert "Delivery (unknown): —" in text and "Total with fees: —" in text
        assert "Recommendation:" not in text and "Best single" not in text


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-CHECKOUT.budget", "R-NO-FABRICATION")
@pytest.mark.parametrize("gap", ["basket", "delivery", "applications", "partial"])
def test_partial_estimate_is_not_a_recommendation_or_a_saving(gap):
    data = _member_split().model_dump(mode="json")
    report = data["checkout"]
    if gap == "basket":
        data["complete"] = False
    elif gap == "delivery":
        report["delivery"]["complete"] = False
    elif gap == "applications":
        report["selected"][1].update(applications=[], omitted_applications=1)
    else:
        report.update(cost_status="partial", complete=False, gaps=["private diagnostic"])
    report["net_savings_rub"] = 999
    for render in BASKET_TEXT:
        text = render(data)
        assert "Incomplete comparison" in text and "Total with fees: 165 ₽" in text
        assert "Recommendation:" not in text and "Saving vs" not in text and "999 ₽" not in text
        assert "private diagnostic" not in text
        if gap == "applications":
            assert "omitted" in text


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-CHECKOUT.budget", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("total_rub", 105),
        ("cost_status", "unpriced"),
        ("selected", []),
        ("omitted_orders", 1),
        ("selected.0.lines.0.line", True),
        ("selected.0.lines.1.line", 1),
        ("selected.0.lines.0.line", 3),
        ("selected.0.lines.0.requested_quantity", 2),
        ("selected.0.lines.0.product_id", ""),
        ("selected.0.lines.0.price_rub", float("nan")),
        ("selected.0.lines.0.line_total_rub", False),
        ("selected.0.store_key", "B"),
        ("selected.0.omitted_lines", 1),
        ("delivery.plans.0.groups.0.lines", [1]),
        ("delivery.plans.0.groups.0.lines", [True, 2]),
        ("delivery.plans.0.groups.0.goods_rub", 105),
        ("delivery.plans.0.groups.0.total_rub", 121),
        ("delivery.plans.0.groups.0.fee_rub", None),
        ("delivery.plans.0.groups.0.other_fee_rub", True),
        ("delivery.plans.0.groups.0.source", "metro"),
        ("delivery.plans.0.groups.0.provenance", "unknown"),
    ],
)
def test_tampered_or_trimmed_selection_cannot_borrow_the_merchandise_winner(field, value):
    wire = _threshold().model_dump(mode="json")
    obj = wire["checkout"]
    *path, key = field.split(".")
    for part in path:
        obj = obj[int(part) if part.isdigit() else part]
    obj[key] = value
    for render in BASKET_TEXT:
        text = render(wire)
        assert "Checkout unavailable" in text and "Recommendation:" not in text
        assert not any(v in text for v in ("105 ₽", "120 ₽", "chosen-900", "витрина", "75 ₽"))


@pytest.mark.req("R-COMPARE-EXPORT.security-escaping", "R-COMPARE-CHECKOUT.budget", "R-INPUT-TRUST")
def test_tampered_display_text_cannot_inject_a_receipt_row_or_reveal_buyer_details():
    raw = _threshold().model_dump(mode="json")
    checkout = raw["checkout"]
    line = checkout["selected"][0]["lines"][0]
    line.update(
        title="\x1b[31m| false\n## forged \u202e [gift](javascript:x) <script>",
        brand="private@example.invalid",
        url="https://example.invalid/?token=private",
    )
    line["freshness"]["warnings"] = ["private"]
    checkout["delivery"]["plans"][0]["groups"][0].update(subscription="private", time_slot="private")
    checkout["selected"][0]["applications"] = [{"applied": False, "discount_rub": 999, "promotion_id": "private"}]
    checkout["explanation"] = "private"
    raw["items"][0]["query"] = "Authorization: Bearer private"
    for render in BASKET_TEXT:
        text = render(raw)
        assert "chosen-900" in text and "Total with fees: 120 ₽" in text
        assert not any(
            v in text for v in ("private", "999 ₽", "\x1b", "\u202e", "<script>", "javascript:", "## forged")
        )


@pytest.mark.req("R-COMPARE-EXPORT.security-escaping", "R-COMPARE-CHECKOUT.delivery")
@pytest.mark.parametrize("change", ["participants", "eligibility", "kind"])
def test_tampered_application_cannot_claim_an_unrelated_group_discount(change):
    wire = _member_split().model_dump(mode="json")
    app = wire["checkout"]["selected"][1]["applications"][0]
    if change == "participants":
        app["participants"][0]["product_id"] = "tea"
    else:
        app[change] = "private"
    for render in BASKET_TEXT:
        text = render(wire)
        assert "Checkout unavailable" in text and "private" not in text and "−70 ₽" not in text


@pytest.mark.req("R-COMPARE-EXPORT.compare-formats", "R-COMPARE-CHECKOUT.shelf")
def test_personalized_comparison_compares_the_two_ranks_without_repricing():
    member = _item("member", 120, variant_id="green")
    member.promotions = native_promotions(member, card_price_rub=70)
    response = _inputs([_item("plain", 100), member], [_item("tea", 30, title="чай")])[1][0]
    old_csv = format_compare_csv(response)
    response.personalized = personalized_shelf(response, profile=ShopperProfile(loyalty_programs=["globus_card"]))
    assert response.personalized.offers[0].standard_rank == 2 and response.cheapest_comparable.price_rub == 100
    for render in (format_compare_markdown, format_compare_table):
        text = render(response)
        assert "Standard: 100 ₽" in text and "Personalized: 70 ₽" in text
        assert "Saving vs standard: 30 ₽" in text and "globus_card" not in text
        first = next(row for row in text.splitlines() if "member" in row)
        assert all(value in first for value in ("green", "globus:A", "120 ₽", "70 ₽"))
        assert "Saving vs" not in render({**response.model_dump(), "complete": False})
    assert format_compare_csv(response) == old_csv


@pytest.mark.req("R-COMPARE-EXPORT.compare-formats", "R-COMPARE-CHECKOUT.shelf")
@pytest.mark.parametrize("render", [format_compare_markdown, format_compare_table])
def test_personalized_comparison_distinguishes_unknown_store_from_invalid_ids(render):
    member = MarketOffer(source="pyaterochka", product_id="115", title="молоко", price_rub=100, in_stock=True)
    member.promotions = native_promotions(member, card_price_rub=70, promo_condition="Х5 Клуб")
    response = _inputs([_item("plain", 90), member], [_tea()])[1][0]
    response.personalized = personalized_shelf(response, profile=ShopperProfile(loyalty_programs=["x5_club"]))
    assert response.personalized.offers[0].store_key == ""
    for data in (response, response.model_dump(mode="json")):
        text = render(data)
        assert "Standard: 90 ₽ · Personalized: 70 ₽" in text
        assert "Saving vs standard: 20 ₽" in text and "x5_club" not in text
        rows = text.splitlines()
        assert any("pyaterochka:— · 115" in row and "#2 100 ₽ → #1 70 ₽" in row for row in rows)
        assert any("globus:A · plain" in row and "#1 90 ₽ → #2 90 ₽" in row for row in rows)

    for field, value in (
        ("store_key", " "),
        ("store_key", "private\n## forged"),
        ("source", ""),
        ("product_id", ""),
        ("variant_id", "private|variant"),
    ):
        wire = response.model_dump(mode="json")
        wire["personalized"]["offers"][0][field] = value
        text = render(wire)
        assert "Personalized comparison unavailable" in text and "private" not in text
