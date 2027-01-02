"""A cheaper line elsewhere must not erase the first store’s own pickup restriction.

START_MODULE_CONTRACT
PURPOSE: Check the retained string basket against the full checkout when their per-item winner is another shop.
SCOPE: Local Magnit and Globus listing and card controls, with no saved prices or network.
DEPENDS: test_pickup_only, compare_connector.server, delivery, delivery_options, models_output; pytest, types.
LINKS: M-COMPARE-BASKET; M-COMPARE-CHECKOUT; R-COMPARE-BASKET.delivery; R-COMPARE-BASKET.store; R-COMPARE-CHECKOUT.delivery.
KEYWORDS: non-winning card, legacy store price, split delivery.
END_MODULE_CONTRACT
START_MODULE_MAP
  _two_stores: Offer the first line for less at a shop that does not stock the second.
  test_*: Check the retained assignments even when the split picks another store or another SKU.
END_MODULE_MAP
"""

from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.delivery import plan_delivery
from compare_connector.delivery_options import DeliveryOptions
from compare_connector.models_output import MarketOffer

from .test_pickup_only import DELIVERY, PICKUP, STORE, _magnit


async def _two_stores(monkeypatch, second):
    tea = {"product_id": "40404", "title": "чай 200 г", "price_rub": 100, "in_stock": True}

    async def search(query, limit):
        return [MarketOffer(source="globus", store_key="5011", **tea)] if query == "чай" else []

    async def card(product_id_or_url):
        return {**tea, "store_id": 5011, "stock_max": 4}

    monkeypatch.setenv("MARKETPLACE_SOURCES", "magnit,globus")
    monkeypatch.setitem(server.SOURCES, "globus", SimpleNamespace(globus_card=card))
    monkeypatch.setitem(server._SEARCH_IMPLS, "globus", search)
    rates = [DELIVERY, {"source": "globus", "store_key": "5011", "fee_rub": 60}]
    basket = await server.compare_basket(
        ["чай", second],
        sources=["magnit", "globus"],
        in_stock_only=True,
        options={
            "location": {"stores": {"magnit": STORE, "globus": "5011"}},
            "freshness": {"verify_before_recommendation": True, "verify_top_n": 2, "require_fresh": True},
            "checkout": {"profile": {}, "delivery": {"method": "delivery", "rates": rates}},
        },
    )
    return basket, rates


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.store", "R-COMPARE-CHECKOUT.delivery")
async def test_retained_legacy_basket_keeps_pickup_on_the_nonwinning_store_line(monkeypatch):
    _magnit(monkeypatch)
    basket, rates = await _two_stores(monkeypatch, "кофе")
    assert basket.best_single_store_total_rub == 200 and basket.split_basket_total_rub == 180
    assert [item.best_offer.source for item in basket.items] == ["globus", "magnit"]
    assert all(not row.item_offers for row in basket.single_store_totals)
    assert "pickup_only" not in basket.model_dump_json()

    # Only the coffee can be delivered from Magnit. Taking its tea too requires a pickup tariff.
    delivered = plan_delivery(basket, DeliveryOptions(method="delivery", rates=rates))
    assert [p.total_rub for p in delivered.plans] == [245]
    assert basket.checkout.total_rub == basket.checkout.standard_total_rub == 245
    assert {(g.source, tuple(g.lines)) for g in delivered.plans[0].groups} == {("magnit", (2,)), ("globus", (1,))}
    either = plan_delivery(basket, DeliveryOptions(method="either", rates=[*rates, PICKUP]))
    assert [p.total_rub for p in either.plans] == [230, 245]
    assert either.plans[0].groups[0].method == "pickup"


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.store")
@pytest.mark.parametrize(("restricted", "totals"), [("20202", []), ("10101", [285])])
async def test_same_store_split_winner_does_not_override_the_reserved_sku(monkeypatch, restricted, totals):
    # Magnit reserves its last 10101 on line one, so its retained second line uses 20202.
    # The split buys the first line at Globus and can still pick 10101 for the second.
    tea = {"title": "чай черный 200 г", "price_rub": 120, "in_stock": True}

    async def search(query, limit):
        ids = ["10101"] if query == "чай" else ["10101", "20202"]
        return [MarketOffer(source="magnit", store_key=STORE, product_id=sku, **tea) for sku in ids]

    async def card(product_id_or_url, store_code):
        return {
            **tea,
            "product_id": product_id_or_url,
            "store_code": STORE,
            "quantity": 1,
            "pickup_only": product_id_or_url == restricted,
        }

    monkeypatch.setattr(server, "SOURCES", {"magnit": SimpleNamespace(magnit_card=card)})
    monkeypatch.setitem(server._SEARCH_IMPLS, "magnit", search)
    monkeypatch.setattr(server, "_record_prices", lambda response: None)
    monkeypatch.delenv("COMPARE_AUTO_CBR_FX", raising=False)
    basket, rates = await _two_stores(monkeypatch, "чай черный")
    assert basket.best_single_store_total_rub == 240 and basket.items[1].best_offer.product_id == "10101"
    report = plan_delivery(basket, DeliveryOptions(method="delivery", rates=rates))
    assert "stock_conflict" in report.gaps and report.recommendation is None
    assert [p.total_rub for p in report.plans] == totals
