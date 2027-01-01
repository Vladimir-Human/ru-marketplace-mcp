"""The same number of roubles must buy the same sale unit at verification.

START_MODULE_CONTRACT
PURPOSE: Keep a changed or unreported weight step out of verified prices, stock and complete baskets.
SCOPE: Synthetic native JSON at the transport boundary; real search, card, comparison and line calculations.
DEPENDS: compare_connector.server, mcp_core.cache, pytest, json.
LINKS: M-ADAPTERS-GROCERY; M-COMPARE-FRESHNESS; M-COMPARE-BASKET; R-COMPARE-BASKET.lines;
       R-OFFER-FRESHNESS.verification; R-COMPARE-BASKET.freshness.
KEYWORDS: selling quantum, per kg, pack size, stock ceiling.
END_MODULE_CONTRACT
START_MODULE_MAP
  _shop: Keep the product, store and price; vary the native sale unit independently on each read.
  test_verified_weight_step: Exercise compare_prices and compare_basket with a second, unchanged line.
  test_displayed_mass_alone_cannot_verify_a_weighed_quote: Do not invent a step from a display label.
END_MODULE_MAP
"""

import json

import pytest
from compare_connector import server
from mcp_core.cache import TTLCache

_STORE = {"lenta": 124, "yandex_eda": "shop_a", "metro": 10, "auchan": 3}
_APPLE_ID = "12345678-abcd-1234-abcd-123456789abc"
_TEA_ID = "12345678-abcd-1234-abcd-123456789def"


def _shop(monkeypatch, source, listed, returned, *, net=None):
    """An integer is grams per step; None is weighed with no step. A fixed pack also weighs 500 g."""
    monkeypatch.setenv("MARKETPLACE_SOURCES", source)
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    shop = server.SOURCES[source]
    monkeypatch.setattr(shop, "_cache", TTLCache(ttl_s=60))

    def item(apples, *, card):
        grams = (returned if card else listed) if apples else "fixed"
        fixed = grams == "fixed"
        price = 100 if apples else 50
        name = "Яблоки" if apples else "Чай"
        if fixed:
            name += " 500 г"
        number = 123456 if apples else 654321
        if source == "lenta":
            units = {"saleUnit": "шт" if fixed else "кг"}
            if not fixed and grams is not None:
                units["saleUnitQuantity"] = grams / 1000
                if card and net is not None:
                    units = {"saleUnit": "г", "saleUnitQuantity": grams}
            return {
                "id": number,
                "name": name,
                "storeId": 124,
                "prices": {"price": price * 100},
                "features": {"isWeight": not fixed},
                "units": units,
                # The parser can fall back to weight.net when the priced quantum is absent.
                "weight": {"net": net} if net is not None else {},
                "count": 2,
            }
        if source == "yandex_eda":
            row = {"name": name, "public_id": _APPLE_ID if apples else _TEA_ID, "price": price, "inStock": 2}
            if not fixed:
                row["weight_data"] = {"quantum_value_g": grams} if grams else {"price_per_kg": 200}
            return row
        # METRO and Auchan count loose stock in kilograms, not in packs.
        qty = 2 if fixed else 1
        step = 1 if fixed else grams / 1000 if grams else None
        if source == "metro":
            return {
                "name": name,
                "article": number,
                "packing": {"type": "шт" if fixed else "кг", "size": step},
                "stocks": [{"store_id": 10, "value": qty, "prices": {"price": price}}],
            }
        return {
            "name": name,
            "code": "apples" if apples else "tea",
            "active": True,
            "price": {"per": "item" if fixed else "weight_kg", "value": price},
            "basketStep": step,
            "stock": {"qty": qty, "storeId": 18},
        }

    async def lenta(method, path, *, body=None):
        if method == "POST":
            data = {"items": [item(body["query"] == "яблоки", card=False)], "total": 1}
        else:
            data = item(path.endswith("/123456"), card=True)
        return 200, json.dumps(data), "R1"

    async def menu(url, label, body):
        product = item(body["text"] == "яблоки", card=False)
        return {"place": {"slug": "shop_a"}, "blocks": [{"payload": {"products": [product]}}]}

    async def eda_card(place_slug, product_public_id, ctx):
        return {"place": {"slug": "shop_a"}, "menu_item": item(product_public_id == _APPLE_ID, card=True)}

    async def metro(label, *, variables, **kwargs):
        card = label == "metro_card"
        apples = variables["value"] == "123456" if card else variables["text"] == "яблоки"
        return {"data": {"search": {"products": {"products": [item(apples, card=card)], "total": 1}}}}

    async def auchan(method, url, label, *, json_body=None, **kwargs):
        if method == "POST":
            return {"items": [item(json_body["query"] == "яблоки", card=False)]}
        return item("code=apples" in url, card=True)

    if source == "yandex_eda":
        monkeypatch.setattr(shop, "_post_json", menu)
        monkeypatch.setattr(shop, "_cdp_fetch_card", eda_card)
    elif source == "lenta":
        monkeypatch.setattr(shop, "_cdp_api_call", lenta)
    elif source == "metro":
        monkeypatch.setattr(shop, "_post_graphql", metro)
    else:
        monkeypatch.setattr(shop, "_fetch_json", auchan)


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.freshness")
@pytest.mark.parametrize(
    ("source", "net"), [*((source, None) for source in _STORE), pytest.param("lenta", 500, id="lenta-net")]
)
@pytest.mark.parametrize(
    ("listed", "returned", "status"),
    [
        (500, 250, "verification_mismatch"),
        (500, 600, "verification_mismatch"),
        (500, "fixed", "verification_mismatch"),
        ("fixed", 500, "verification_mismatch"),
        (500, None, "verification_failed"),
        (None, 500, "verification_failed"),
        (None, None, "verification_failed"),
        (500, 500, "card_verified"),
        ("fixed", "fixed", "card_verified"),
    ],
)
async def test_verified_weight_step(monkeypatch, source, net, listed, returned, status):
    _shop(monkeypatch, source, listed, returned, net=net)
    args = {
        "sources": [source],
        "eur_rub_rate": 100,
        "in_stock_only": True,
        "options": {
            "location": {"stores": {source: _STORE[source]}},
            "freshness": {"verify_before_recommendation": True},
        },
    }
    items = [{"query": "яблоки", "quantity": 1, "unit": "kg"}, {"query": "чай", "quantity": 1, "unit": "package"}]
    (row,) = (await server.compare_prices("яблоки", **args)).offers
    basket = await server.compare_basket(items, **args)
    (store,) = basket.single_store_totals
    assert row.store_key == store.store_key == ("18" if source == "auchan" else str(_STORE[source]))
    assert row.price_rub == 100 and row.sale_terms.step_kg == (0.5 if listed == 500 else None)
    verified = status == "card_verified"
    proof = row.freshness
    assert (proof.verification_status, proof.price_verified, proof.stock_verified, basket.split_complete) == (
        status,
        verified,
        verified,
        verified,
    )
    if not verified:
        assert basket.items[0].best_offer is None and basket.best_single_store_total_rub is None
        assert not store.complete_coverage and basket.split_missing_items == store.missing_items == ["яблоки"]
        assert basket.split_basket_total_rub == store.total_rub == 50
        return
    purchase = basket.items[0].best_offer.purchase
    assert purchase.sale_units == purchase.available_sale_units == 2
    assert purchase.estimated is (listed != "fixed") and purchase.purchased_quantity == 1
    expected = 100 if source == "auchan" and listed == 500 else 200
    assert purchase.line_total_rub == expected
    assert basket.best_single_store_total_rub == basket.split_basket_total_rub == expected + 50


@pytest.mark.req("R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize("returned", ["weight", "piece"])
async def test_displayed_mass_alone_cannot_verify_a_weighed_quote(monkeypatch, returned):
    """Lavka reports the same display amount as Eda, but not an identified price step."""
    shop = server.SOURCES["lavka"]
    row = {
        "type": "good",
        "id": "123456",
        "deepLink": "apples",
        "title": "Яблоки",
        "currentPrice": 100,
        "available": True,
        "amount": "500 г",
    }

    async def fetch(url, label, body):
        if label == "lavka_search":
            listing = {**row, "options": {"quantityType": "weight"}}
            return {"layoutItems": [{"type": "good", "id": "123456"}], "cacheProducts": [listing]}
        return {"product": {**row, "options": {"quantityType": returned}}}

    monkeypatch.setenv("MARKETPLACE_SOURCES", "lavka")
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    monkeypatch.setattr(shop, "_cache", TTLCache(ttl_s=60))
    monkeypatch.setattr(shop, "_post_json", fetch)
    result = await server.compare_prices(
        "яблоки",
        sources=["lavka"],
        in_stock_only=True,
        eur_rub_rate=100,
        options={"freshness": {"verify_before_recommendation": True}},
    )
    (offer,) = result.offers
    assert offer.price_rub == 100 and offer.sale_terms.basis == "weight_step" and offer.sale_terms.step_kg is None
    expected = "verification_failed" if returned == "weight" else "verification_mismatch"
    assert offer.freshness.verification_status == expected
    assert not offer.freshness.price_verified and not offer.freshness.stock_verified
    assert result.cheapest_comparable is None
