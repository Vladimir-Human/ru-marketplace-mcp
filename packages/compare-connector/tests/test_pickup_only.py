"""A card can confirm an in-stock pack without offering it for delivery.

START_MODULE_CONTRACT
PURPOSE: Exercise the public basket through card verification, SKU choice and actual tariff selection.
SCOPE: Typed Magnit search and card controls; no network, saved prices or live checkout.
DEPENDS: compare_connector.server, delivery, delivery_options; magnit_connector.models_output, pytest, types.
LINKS: M-COMPARE-FRESHNESS; M-COMPARE-CHECKOUT; R-COMPARE-BASKET.delivery; R-COMPARE-BASKET.lines;
       R-COMPARE-CHECKOUT.delivery; R-OFFER-FRESHNESS.verification.
END_MODULE_CONTRACT
START_MODULE_MAP
  _magnit: Supply fixed packs at one quoted store; the restriction exists on the card only.
  _basket: Request full card checks and declared rates for that store.
  test_*: A method restriction follows the selected pack, not the whole source or the cheapest tariff.
END_MODULE_MAP
"""

from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.delivery import plan_delivery
from compare_connector.delivery_options import DeliveryOptions
from magnit_connector.models_output import MagnitCardResponse, MagnitProduct, MagnitSearchResponse

STORE = "123456"
DELIVERY = {"source": "magnit", "store_key": STORE, "method": "delivery", "fee_rub": 5}
PICKUP = {**DELIVERY, "method": "pickup", "fee_rub": 30, "min_order_rub": 200}


def _magnit(monkeypatch, *, alternative=False):
    rows = {"чай": [("10101", 120)], "кофе": [("20202", 80)]}
    if alternative:
        rows["чай"].append(("30303", 130))
    products = {}
    cards = {}
    for query, prices in rows.items():
        products[query] = []
        for sku, price in prices:
            fields = {
                "product_id": sku,
                "title": f"{query} 200 г",
                "weight_g": 200,
                "price_rub": price,
                "price_kind": "regular",
                "in_stock": True,
                "quantity": 4,
                "store_code": STORE,
                "quoted_store_code": STORE,
            }
            products[query].append(MagnitProduct(**fields))
            cards[sku] = MagnitCardResponse(**fields, pickup_only=sku == "10101")

    async def search(query, **kwargs):
        return MagnitSearchResponse(query=query, store_code=STORE, items=products[query], returned=len(products[query]))

    async def card(product_id_or_url, **kwargs):
        return cards[product_id_or_url]

    monkeypatch.setenv("MARKETPLACE_SOURCES", "magnit")
    monkeypatch.delenv("COMPARE_AUTO_CBR_FX", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"magnit": SimpleNamespace(magnit_search=search, magnit_card=card)})
    monkeypatch.setattr(server, "_record_prices", lambda response: None)
    return cards["10101"]


async def _basket(method, *rates, legacy=False, strict=True):
    queries = ["чай", "кофе"]
    return await server.compare_basket(
        queries if legacy else [{"query": query, "quantity": 1, "unit": "package"} for query in queries],
        sources=["magnit"],
        in_stock_only=strict,
        options={
            "location": {"stores": {"magnit": STORE}},
            "freshness": {"verify_before_recommendation": True, "verify_top_n": 2, "require_fresh": strict},
            "checkout": {"profile": {}, "delivery": {"method": method, "rates": list(rates)}},
        },
    )


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-BASKET.lines", "R-COMPARE-CHECKOUT.delivery")
@pytest.mark.parametrize("legacy", [False, True])
async def test_only_an_explicit_pickup_restriction_vetoes_the_delivered_order(monkeypatch, legacy):
    card = _magnit(monkeypatch)
    for flag in (None, False):
        card.pickup_only = flag
        control = await _basket("delivery", DELIVERY, legacy=legacy)
        assert control.checkout.complete and control.checkout.total_rub == 205
    card.pickup_only = True
    basket = await _basket("delivery", DELIVERY, legacy=legacy)
    assert basket.complete and basket.split_complete and basket.best_single_store_total_rub == 200
    assert all(
        item.best_offer.freshness.price_verified and item.best_offer.freshness.stock_verified for item in basket.items
    )
    report = basket.checkout
    assert report.standard_goods_rub == report.personalized_goods_rub == 200
    assert report.total_rub is None and report.standard_total_rub is None
    assert not report.complete and not report.selected and report.cost_status == "unpriced"
    assert "pickup_only" in report.gaps and "unknown_fee" not in report.gaps
    for result in (report.delivery, report.standard_delivery):
        assert not result.plans and result.recommendation is None and result.minimum_rejections == 0


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-CHECKOUT.delivery")
async def test_either_uses_eligible_pickup_even_when_delivery_is_cheaper(monkeypatch):
    _magnit(monkeypatch)
    pickup = (await _basket("pickup", DELIVERY, PICKUP)).checkout
    assert pickup.complete and pickup.total_rub == 230
    either = (await _basket("either", DELIVERY, PICKUP)).checkout
    assert either.complete and either.total_rub == either.standard_total_rub == 230
    for result in (either.delivery, either.standard_delivery):
        assert result.recommendation == "single" and result.plans[0].groups[0].method == "pickup"


@pytest.mark.req("R-COMPARE-BASKET.delivery")
async def test_delivery_cannot_bypass_a_pickup_minimum(monkeypatch):
    _magnit(monkeypatch)
    report = (await _basket("either", DELIVERY, {**PICKUP, "min_order_rub": 200.01})).checkout
    assert report.delivery.minimum_rejections == 1 and report.delivery.unpriced is None
    assert not report.selected and report.total_rub is None and report.delivery.recommendation is None


@pytest.mark.req("R-COMPARE-BASKET.delivery")
async def test_unpriced_pickup_does_not_make_delivery_an_alternative(monkeypatch):
    _magnit(monkeypatch)
    report = (await _basket("either", DELIVERY, {**PICKUP, "fee_rub": None})).checkout
    assert not report.complete and "unknown_fee" in report.gaps
    assert report.delivery.unpriced.groups[0].method == "pickup"
    assert not report.selected and not report.delivery.plans and report.total_rub is None


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-OFFER-FRESHNESS.verification")
async def test_pickup_is_not_stock_confirmation(monkeypatch):
    card = _magnit(monkeypatch)
    card.in_stock, card.quantity = False, 0
    unavailable = (await _basket("pickup", PICKUP)).checkout
    assert not unavailable.complete and not unavailable.selected and unavailable.total_rub is None
    card.in_stock, card.quantity = None, None
    uncertain = (await _basket("either", DELIVERY, PICKUP, strict=False)).checkout
    assert not uncertain.complete and uncertain.delivery.recommendation is None
    assert "freshness_unconfirmed" in uncertain.gaps
    assert uncertain.total_rub == 230 and uncertain.delivery.plans[0].groups[0].method == "pickup"


@pytest.mark.req("R-COMPARE-BASKET.delivery", "R-COMPARE-CHECKOUT.delivery")
async def test_restriction_belongs_to_the_chosen_sku_not_the_branch(monkeypatch):
    _magnit(monkeypatch, alternative=True)
    basket = await _basket("delivery", DELIVERY)
    assert basket.best_single_store_total_rub == 200
    assert basket.checkout.total_rub == 215 and basket.checkout.delivery.recommendation == "single"
    assert basket.checkout.selected[0].lines[0].product_id == "30303"


@pytest.mark.req("R-COMPARE-BASKET.delivery")
@pytest.mark.parametrize("legacy", [False, True])
async def test_retained_basket_keeps_the_same_method_restriction(monkeypatch, legacy):
    _magnit(monkeypatch)
    basket = await _basket("pickup", PICKUP, legacy=legacy)
    assert basket.checkout.total_rub == 230
    report = plan_delivery(basket, DeliveryOptions(method="either", rates=[DELIVERY, PICKUP]))
    assert report.plans[0].total_rub == 230 and report.plans[0].groups[0].method == "pickup"
