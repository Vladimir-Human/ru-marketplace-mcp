"""Recheck the selected order, not the cheapest items before fees.

START_MODULE_CONTRACT
PURPOSE: Bind item evidence and tariff floors to the actual selection, never the cheapest shelf alternative.
SCOPE: Local offer inputs, deterministic delivery totals and no network access.
DEPENDS: test_checkout, compare_connector checkout, basket_lines, export, models_output, unit_price, pytest.
LINKS: R-COMPARE-CHECKOUT.delivery, R-COMPARE-BASKET.freshness, R-COMPARE-BASKET.store.
       M-COMPARE-CHECKOUT, R-COMPARE-CHECKOUT.basket, R-COMPARE-EXPORT.basket-formats, R-NO-FABRICATION.
KEYWORDS: pack size, conflicting volume, native measurements.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_selected_* / test_different_*: Keep only the selected SKU’s consistent quantity and verification evidence.
  test_unidentified_*: Refuse to combine unscoped stores.
END_MODULE_MAP
"""

import pytest
from compare_connector.basket_lines import BasketLine
from compare_connector.export import format_basket_markdown, format_basket_table
from compare_connector.models_output import OfferFreshness, SaleTerms
from compare_connector.unit_price import enrich_offers_unit_price

from .test_checkout import _inputs, _offer, _plan, _rate, _tea


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery", "R-COMPARE-BASKET.freshness")
def test_selected_sku_keeps_its_own_size_price_evidence_and_minimum():
    shelf = _offer("cheap", 75, freshness=OfferFreshness(data_origin="cache", cache_hit=True))
    checked = OfferFreshness(data_origin="product_card", cache_hit=False, price_verified=True, stock_verified=True)
    pack = _offer("free", 90, sale_terms=SaleTerms(available=10, volume_ml=900), freshness=checked)
    inputs = _inputs([shelf, pack], [_tea(price=30)])
    rate = _rate("A", 40, min_order_rub=95, free_from_rub=120)
    result = _plan(inputs, options={"delivery": {"rates": [rate]}}).model_dump(mode="json")
    group = result["delivery"]["plans"][0]["groups"][0]
    chosen = result["selected"][0]["lines"][0]
    assert chosen["product_id"] == "free" and result["total_rub"] == 120
    assert group["min_order_rub"] == 95
    assert chosen["freshness"] == checked.model_dump(mode="json")
    assert (chosen["package_quantity"], chosen["unit_price_unit"]) == (0.9, "l")


@pytest.mark.req("R-COMPARE-CHECKOUT.delivery")
def test_different_native_package_units_are_not_equivalent():
    pack = _offer("ambiguous", 100, sale_terms=SaleTerms(available=5, volume_ml=900, weight_g=900))
    data = _plan(_inputs([pack], [_tea()])).model_dump(mode="json")
    row = data["selected"][0]["lines"][0]
    assert row["package_quantity"] is None and row["unit_price_unit"] is None


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-EXPORT.basket-formats", "R-NO-FABRICATION")
def test_selected_pack_does_not_restore_a_conflicting_title_measurement():
    litres = [BasketLine(query="молоко", quantity=1, unit="l"), BasketLine(query="чай", quantity=1, unit="package")]
    for ml, expected in ((1000, (1, "l")), (900, (None, None))):
        milk = _offer("milk", 100, title="Молоко 1 л", sale_terms=SaleTerms(available=10, volume_ml=ml))
        offers = enrich_offers_unit_price([milk])
        assert (offers[0].package_quantity, offers[0].unit_price_unit) == (1, "l")
        required = _plan(_inputs(offers, [_tea()], lines=litres))
        assert bool(required.selected) is (ml == 1000)

        inputs = _inputs(offers, [_tea()])
        basket = inputs[0]
        basket.checkout = _plan(inputs)
        wire = basket.model_dump(mode="json")
        row = wire["checkout"]["selected"][0]["lines"][0]
        assert wire["checkout"]["personalized_goods_rub"] == 150 and row["sale_units"] == 1
        assert (row["package_quantity"], row["unit_price_unit"]) == expected
        for render in (format_basket_markdown, format_basket_table):
            text = render(wire)
            assert "Goods: 150 ₽" in text and "requested 1 package" in text
            assert (" · 1 l · " in text) is (ml == 1000) and " · 0.9 l · " not in text


@pytest.mark.req("R-COMPARE-BASKET.store", "R-GROCERY-LOCATION.evidence")
@pytest.mark.parametrize("source", ["lavka", "vkusvill", "lenta"])
@pytest.mark.parametrize("legacy", [True, False])
def test_unidentified_grocery_points_cannot_make_one_checkout(source, legacy):
    first = _offer("milk", 90, source=source, store="")
    second = _tea(price=40, source=source, store="")
    basket, _, _ = _inputs([first], [second], legacy=legacy)
    assert basket.split_complete and basket.split_basket_total_rub == 130
    assert basket.best_single_store is None and basket.best_single_store_total_rub is None
    assert not any(row.complete_coverage for row in basket.single_store_totals)
    assert any(w.startswith("store_unknown:") for w in basket.warnings)
