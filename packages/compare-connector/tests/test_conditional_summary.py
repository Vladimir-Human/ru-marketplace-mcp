"""Offline requirement and adversarial tests for compare_connector.conditional_summary."""
# START_MODULE_CONTRACT
# PURPOSE: Verify complementary conditional/loyalty/bulk savings summary without mutating everyday ranking or leaking OOS/FX.
# SCOPE: Pure offline unit, boundary, NaN/inf/bool, OOS and foreign-currency tests; zero network or browser I/O.
# DEPENDS: compare_connector.conditional_summary; compare_connector.models_output; pytest; stdlib math.
# LINKS: M-COMPARE-CONDITIONAL-SUMMARY; R-COMPARE-CONDITIONAL-SUMMARY; R-COMPARE-CONDITIONAL-PRICE; R-NO-FABRICATION; R-OFFLINE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_summarize_conditional_savings_all_kinds: Prove wallet, card, club, wholesale, bonus and Yandex Pay savings math.
# test_savings_strictly_positive_and_no_everyday_baseline: Prove non-cheaper conditionals drop and missing everyday never fabricates savings.
# test_safety_filters_oos_fx_nan_inf_bool_and_none: Prove OOS, non-RUB, NaN, inf, <=0 and bool are excluded safely.
# test_strictly_complementary_no_mutation: Prove offers list and MarketOffer objects are never mutated or reordered.
# END_MODULE_MAP

from __future__ import annotations

import math

import pytest
from compare_connector.conditional_summary import (
    ConditionalSavingsSummary,
    format_condition_label,
    summarize_conditional_savings,
)
from compare_connector.models_output import MarketOffer


# START_BLOCK_SUMMARY_TESTS
@pytest.mark.req("R-COMPARE-CONDITIONAL-SUMMARY.summary")
def test_summarize_conditional_savings_all_kinds():
    """Find cheapest conditional offer across wallet/card/club/wholesale/bonus/subscription with exact positive savings."""
    offers = [
        MarketOffer(source="dns", product_id="d1", title="SSD 1TB", price_rub=10_000.0, in_stock=True),
        MarketOffer(
            source="wildberries",
            product_id="w1",
            title="SSD 1TB",
            price_rub=None,
            price_native=9_100.0,
            price_kind="wallet",
            in_stock=True,
        ),
        MarketOffer(
            source="ozon",
            product_id="o1",
            title="SSD 1TB",
            price_rub=10_200.0,
            price_native=8_800.0,
            price_kind="card",
            in_stock=True,
        ),
        MarketOffer(
            source="onlinetrade",
            product_id="ot1",
            title="SSD 1TB",
            price_rub=None,
            price_native=9_400.0,
            price_kind="club",
            in_stock=True,
        ),
        MarketOffer(
            source="yandex_market",
            product_id="y1",
            title="SSD 1TB",
            price_rub=10_100.0,
            price_with_subscription_rub=9_300.0,
            in_stock=True,
        ),
        {
            "source": "nix",
            "product_id": "n1",
            "title": "SSD 1TB",
            "price_rub": 10_500.0,
            "price_native": 9_000.0,
            "price_kind": "wholesale",
            "currency": "rub",
            "in_stock": True,
        },
        {
            "source": "mvideo",
            "product_id": "m1",
            "title": "SSD 1TB",
            "price_rub": 10_400.0,
            "price_native": 9_500.0,
            "price_kind": "bonus",
            "currency": "rub",
            "in_stock": True,
        },
    ]

    summary = summarize_conditional_savings(offers)
    assert isinstance(summary, ConditionalSavingsSummary)
    assert summary.everyday_cheapest is not None
    assert summary.everyday_cheapest.source == "dns"
    assert summary.everyday_cheapest.price_rub == 10_000.0

    assert summary.conditional_cheapest is not None
    assert summary.conditional_cheapest.source == "ozon"
    assert summary.conditional_cheapest.price_kind == "card"
    assert summary.conditional_cheapest.condition_label == "Ozon Card"
    assert summary.conditional_cheapest.conditional_price_rub == 8_800.0
    assert summary.conditional_cheapest.savings_vs_everyday_rub == 1_200.0
    assert summary.conditional_cheapest.savings_pct == 12.0
    assert "Ozon Card" in summary.conditional_cheapest.caveat
    assert "everyday" in summary.conditional_cheapest.caveat.lower()

    # All 6 conditional offers beat 10_000 RUB and are sorted cheapest-first.
    assert len(summary.all_conditional_offers) == 6
    prices = [item.conditional_price_rub for item in summary.all_conditional_offers]
    assert prices == sorted(prices)
    assert all(
        item.savings_vs_everyday_rub is not None and item.savings_vs_everyday_rub > 0
        for item in summary.all_conditional_offers
    )


@pytest.mark.req("R-COMPARE-CONDITIONAL-SUMMARY.summary")
def test_price_native_below_price_rub_without_explicit_kind():
    """Detect conditional saving when price_native < price_rub even if price_kind is unset or regular."""
    offers = [
        {
            "source": "regard",
            "product_id": "r1",
            "title": "GPU",
            "price_rub": 50_000.0,
            "price_native": 47_500.0,
            "price_kind": None,
            "currency": "rub",
        }
    ]
    summary = summarize_conditional_savings(offers)
    assert summary.everyday_cheapest is not None
    assert summary.everyday_cheapest.price_rub == 50_000.0
    assert summary.conditional_cheapest is not None
    assert summary.conditional_cheapest.conditional_price_rub == 47_500.0
    assert summary.conditional_cheapest.savings_vs_everyday_rub == 2_500.0
    assert format_condition_label("wildberries", "wallet") == "WB Wallet"
    assert format_condition_label("yandex_market", "subscription") == "Yandex Pay"


@pytest.mark.req("R-COMPARE-CONDITIONAL-SUMMARY.summary")
def test_savings_strictly_positive_and_no_everyday_baseline():
    """Conditional offers >= everyday price yield no savings; conditional-only lists never fabricate savings."""
    # Conditional >= everyday -> no savings reported.
    offers_no_saving = [
        MarketOffer(source="dns", product_id="1", title="Kettle", price_rub=2_000.0),
        MarketOffer(
            source="ozon", product_id="2", title="Kettle", price_rub=None, price_native=2_000.0, price_kind="card"
        ),
        MarketOffer(
            source="wildberries",
            product_id="3",
            title="Kettle",
            price_rub=None,
            price_native=2_300.0,
            price_kind="wallet",
        ),
    ]
    no_saving = summarize_conditional_savings(offers_no_saving)
    assert no_saving.everyday_cheapest is not None
    assert no_saving.conditional_cheapest is None
    assert no_saving.all_conditional_offers == ()

    # Conditional-only (no everyday RUB price) -> conditional reported, savings_vs_everyday_rub is None (not 0).
    offers_cond_only = [
        MarketOffer(
            source="wildberries",
            product_id="3",
            title="Kettle",
            price_rub=None,
            price_native=1_800.0,
            price_kind="wallet",
        ),
    ]
    cond_only = summarize_conditional_savings(offers_cond_only)
    assert cond_only.everyday_cheapest is None
    assert cond_only.conditional_cheapest is not None
    assert cond_only.conditional_cheapest.conditional_price_rub == 1_800.0
    assert cond_only.conditional_cheapest.savings_vs_everyday_rub is None
    assert cond_only.conditional_cheapest.savings_pct is None
    assert "no everyday" in cond_only.caveat.lower()


# END_BLOCK_SUMMARY_TESTS


# START_BLOCK_SAFETY_TESTS
@pytest.mark.req("R-COMPARE-CONDITIONAL-SUMMARY.safety")
def test_safety_filters_oos_fx_nan_inf_bool_and_none():
    """Exclude OOS, foreign currencies (CNY/USD), NaN, +/-inf, <=0, None and bool without crashing."""
    offers = [
        # Valid everyday baseline.
        {
            "source": "dns",
            "product_id": "1",
            "title": "Mouse",
            "price_rub": 5_000.0,
            "currency": "rub",
            "in_stock": True,
        },
        # OOS cheap wallet offer MUST be excluded!
        {
            "source": "wildberries",
            "product_id": "oos",
            "title": "Mouse",
            "price_rub": None,
            "price_native": 1_000.0,
            "price_kind": "wallet",
            "currency": "rub",
            "in_stock": False,
        },
        # Foreign currency Taobao offer MUST be excluded (never compare 200 CNY against 5000 RUB)!
        {
            "source": "taobao",
            "product_id": "fx",
            "title": "Mouse",
            "price_rub": None,
            "price_native": 200.0,
            "price_kind": "coupon",
            "currency": "cny",
            "in_stock": True,
        },
        # NaN, +inf, -inf, <=0, bool, None chaos inputs.
        {
            "source": "ozon",
            "product_id": "nan",
            "title": "M",
            "price_rub": None,
            "price_native": math.nan,
            "price_kind": "card",
            "currency": "rub",
        },
        {
            "source": "ozon",
            "product_id": "inf",
            "title": "M",
            "price_rub": None,
            "price_native": math.inf,
            "price_kind": "card",
            "currency": "rub",
        },
        {
            "source": "ozon",
            "product_id": "ninf",
            "title": "M",
            "price_rub": None,
            "price_native": -math.inf,
            "price_kind": "card",
            "currency": "rub",
        },
        {
            "source": "ozon",
            "product_id": "zero",
            "title": "M",
            "price_rub": None,
            "price_native": 0.0,
            "price_kind": "card",
            "currency": "rub",
        },
        {
            "source": "ozon",
            "product_id": "neg",
            "title": "M",
            "price_rub": None,
            "price_native": -500.0,
            "price_kind": "card",
            "currency": "rub",
        },
        {
            "source": "ozon",
            "product_id": "bool",
            "title": "M",
            "price_rub": None,
            "price_native": True,
            "price_kind": "card",
            "currency": "rub",
        },
        {
            "source": "ozon",
            "product_id": "none",
            "title": "M",
            "price_rub": None,
            "price_native": None,
            "price_kind": "card",
            "currency": "rub",
        },
    ]

    summary = summarize_conditional_savings(offers)
    assert summary.everyday_cheapest is not None
    assert summary.everyday_cheapest.price_rub == 5_000.0
    assert summary.conditional_cheapest is None
    assert summary.skipped_oos == 1
    assert summary.skipped_non_rub == 1
    assert summary.skipped_invalid >= 6

    # Invalid explicit everyday_cheapest (OOS, FX, NaN, bool, conditional) is rejected safely.
    valid_wallet = [
        {
            "source": "wildberries",
            "product_id": "w1",
            "title": "Mouse",
            "price_rub": None,
            "price_native": 4_000.0,
            "price_kind": "wallet",
            "currency": "rub",
        }
    ]
    for bad_baseline in (
        math.nan,
        math.inf,
        -100.0,
        0.0,
        True,
        False,
        {"source": "taobao", "price_rub": 100.0, "currency": "cny"},
        {"source": "dns", "price_rub": 4500.0, "currency": "rub", "in_stock": False},
    ):
        res = summarize_conditional_savings(valid_wallet, everyday_cheapest=bad_baseline)
        assert res.everyday_cheapest is None
        assert res.conditional_cheapest is not None
        assert res.conditional_cheapest.savings_vs_everyday_rub is None

    # Valid explicit numeric everyday_cheapest works cleanly.
    explicit = summarize_conditional_savings(valid_wallet, everyday_cheapest=4_600.0)
    assert explicit.everyday_cheapest is not None
    assert explicit.everyday_cheapest.price_rub == 4_600.0
    assert explicit.conditional_cheapest is not None
    assert explicit.conditional_cheapest.savings_vs_everyday_rub == 600.0


@pytest.mark.req("R-COMPARE-CONDITIONAL-SUMMARY.no-rank-mutation")
def test_strictly_complementary_no_mutation():
    """summarize_conditional_savings never alters input list ordering or offer price_rub fields."""
    offer_a = MarketOffer(source="dns", product_id="a", title="Item", price_rub=10_000.0)
    offer_b = MarketOffer(
        source="ozon", product_id="b", title="Item", price_rub=10_500.0, price_native=8_900.0, price_kind="card"
    )
    offers = [offer_a, offer_b]
    before = [o.model_dump() for o in offers]

    summary = summarize_conditional_savings(offers, everyday_cheapest=offer_a)
    assert summary.conditional_cheapest is not None
    assert summary.conditional_cheapest.savings_vs_everyday_rub == 1_100.0
    assert [o.model_dump() for o in offers] == before
    assert offers[0] is offer_a and offers[1] is offer_b

    # Empty offer list, sub-kopek rounding and in_stock_only filtering behave cleanly.
    empty = summarize_conditional_savings([])
    assert empty.everyday_cheapest is None
    assert empty.conditional_cheapest is None
    assert empty.caveat == ""

    sub_kopek = summarize_conditional_savings(
        [
            {
                "source": "ozon",
                "product_id": "1",
                "title": "X",
                "price_rub": 1000.004,
                "price_native": 1000.001,
                "currency": "rub",
            }
        ]
    )
    assert sub_kopek.conditional_cheapest is None

    unlabeled_stock = [
        {"source": "dns", "product_id": "1", "title": "X", "price_rub": 5000.0, "currency": "rub", "in_stock": True},
        {
            "source": "wildberries",
            "product_id": "2",
            "title": "X",
            "price_rub": None,
            "price_native": 4200.0,
            "price_kind": "wallet",
            "currency": "rub",
            "in_stock": None,
        },
    ]
    strict_stock = summarize_conditional_savings(unlabeled_stock, in_stock_only=True)
    assert strict_stock.conditional_cheapest is None
    assert strict_stock.skipped_oos == 1


@pytest.mark.req("R-COMPARE-CONDITIONAL-SUMMARY.safety", "R-COMPARE-CONDITIONAL-SUMMARY.summary")
def test_customs_duty_and_aggregator_min_never_fabricated_as_discounts():
    """Customs duty pre-duty checkout prices, aggregator_min, foreign and unknown kinds never fabricate discounts."""
    offers = [
        # Real cross-border MarketOffer: price_rub=62000 includes 7000 RUB customs duty; price_native=55000 is pre-duty!
        MarketOffer(
            source="ozon",
            product_id="cb1",
            title="GPU Global",
            price_rub=62_000.0,
            price_native=55_000.0,
            price_kind="regular",
            customs_duty_rub=7_000.0,
            landed_price_rub=62_000.0,
            customs_regime="ozon_estimate",
            currency="rub",
            in_stock=True,
        ),
        # Real Price.ru offer: aggregator_min ("от X ₽") is NOT a conditional loyalty discount!
        {
            "source": "priceru",
            "product_id": "p1",
            "title": "GPU",
            "price_rub": None,
            "price_native": 24_990.0,
            "price_kind": "aggregator_min",
            "currency": "rub",
            "in_stock": True,
        },
        # Unknown/foreign price_kind with omitted currency must NOT fabricate a 50 RUB discount!
        {
            "source": "taobao",
            "product_id": "t1",
            "title": "GPU",
            "price_rub": None,
            "price_native": 50.0,
            "price_kind": "foreign",
        },
        {
            "source": "dns",
            "product_id": "d1",
            "title": "GPU",
            "price_rub": 65_000.0,
            "currency": "rub",
            "in_stock": True,
        },
    ]
    summary = summarize_conditional_savings(offers)
    assert summary.everyday_cheapest is not None
    assert summary.everyday_cheapest.price_rub == 62_000.0
    assert summary.conditional_cheapest is None
    assert summary.all_conditional_offers == ()

    # Explicit NIX prepayment condition label works cleanly.
    assert format_condition_label("nix", "prepayment") == "NIX prepayment"
    nix_summary = summarize_conditional_savings(
        [
            {"source": "dns", "product_id": "1", "title": "RAM", "price_rub": 12_000.0, "currency": "rub"},
            {
                "source": "nix",
                "product_id": "2",
                "title": "RAM",
                "price_rub": None,
                "price_native": 11_200.0,
                "price_kind": "prepayment",
                "currency": "rub",
            },
        ]
    )
    assert nix_summary.conditional_cheapest is not None
    assert nix_summary.conditional_cheapest.condition_label == "NIX prepayment"
    assert nix_summary.conditional_cheapest.savings_vs_everyday_rub == 800.0


# END_BLOCK_SAFETY_TESTS
