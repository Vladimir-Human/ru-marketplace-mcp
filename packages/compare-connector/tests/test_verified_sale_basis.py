"""The same number of roubles must buy the same sale unit at verification.

START_MODULE_CONTRACT
PURPOSE: Keep a changed or unreported weight step out of verified prices, stock and complete baskets.
SCOPE: Synthetic native JSON at the transport boundary; real search, card, comparison and line calculations.
DEPENDS: compare_connector.server, mcp_core.cache, pytest, json.
LINKS: M-ADAPTERS-GROCERY; M-COMPARE-FRESHNESS; M-COMPARE-BASKET; R-COMPARE-BASKET.lines;
       R-OFFER-FRESHNESS.verification; R-COMPARE-BASKET.freshness.
       M-YANDEX-EDA-PARSER; R-YANDEX-EDA-CONNECTOR.prices; R-COMPARE-UNIT-PRICE.offer-fields.
KEYWORDS: selling quantum, per kg, pack size, stock ceiling.
END_MODULE_CONTRACT
START_MODULE_MAP
  _shop: Keep the product, store and price; vary the native sale unit independently on each read.
  test_verified_weight_step: Exercise compare_prices and compare_basket with a second, unchanged line.
  test_eda_selling_step_on_both_reads: Require a real Eda quantum on each side of a weighed quote.
  test_eda_display_weight_preserves_only_proven_amounts: Keep labels and rates independent of pack size.
  test_eda_rate_and_basket_follow_the_selling_quantum: Distinguish the display weight, priced step and quoted rate.
  test_eda_card_cannot_verify_a_different_rate: Check the kg rate independently of step price and stock.
  test_eda_cashback_cannot_hide_a_conditional_price: Keep mixed price badges out of everyday ranking.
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
            if isinstance(grams, dict):  # Vary Eda’s displayed weight independently of its selling quantum.
                return {**row, **grams}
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


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-OFFER-FRESHNESS.verification", "R-COMPARE-UNIT-PRICE.offer-fields")
@pytest.mark.parametrize(
    ("listed", "returned", "status"),
    [
        ("step", "display", "verification_failed"),
        ("display", "step", "verification_failed"),
        ("display", "display", "verification_failed"),
        ("display", "missing", "verification_failed"),
        ("missing", "display", "verification_failed"),
        ("display", "pack", "verification_mismatch"),
        ("pack", "display", "verification_mismatch"),
        ("step", "native", "card_verified"),
        ("native", "step", "card_verified"),
        ("pack", "pack", "card_verified"),
    ],
)
async def test_eda_selling_step_on_both_reads(monkeypatch, listed, returned, status):
    """A 500 g label and a matching rate do not establish what the 100 RUB price buys."""
    weights = {
        "step": {"weight_data": {"quantum_value_g": 500}},
        "native": {"weight": "500 г", "weight_data": {"quantim_value_g": 500}},
        "display": {"weight": "500 г", "weight_data": {"price_per_kg": 200}},
        "missing": {"weight_data": {"price_per_kg": 200}},
        "pack": {"weight": "500 г"},
    }
    _shop(monkeypatch, "yandex_eda", weights[listed], weights[returned])
    args = {
        "sources": ["yandex_eda"],
        "eur_rub_rate": 100,
        "in_stock_only": True,
        "options": {
            "location": {"stores": {"yandex_eda": "shop_a"}},
            "freshness": {"verify_before_recommendation": True},
        },
    }
    result = await server.compare_prices("яблоки", **args)
    (row,) = result.offers
    items = [{"query": "яблоки", "quantity": 1, "unit": "kg"}, {"query": "чай", "quantity": 1, "unit": "package"}]
    basket = await server.compare_basket(items, **args)
    assert row.price_rub == 100 and row.in_stock is True and row.store_key == "shop_a"
    verified = status == "card_verified"
    proof = row.freshness
    assert (proof.verification_status, proof.price_verified, proof.stock_verified, basket.split_complete) == (
        status,
        verified,
        verified,
        verified,
    )
    assert (result.cheapest_comparable is not None) is verified
    assert row.sale_terms.step_kg == (0.5 if listed in ("step", "native") else None)
    assert row.package_quantity == (None if listed in ("display", "missing") else 0.5)
    assert basket.split_basket_total_rub == (250 if verified else 50)
    assert basket.best_single_store_total_rub == (250 if verified else None)
    if verified:
        purchase = basket.items[0].best_offer.purchase
        assert purchase.estimated is (listed != "pack")
        assert purchase.sale_units == purchase.available_sale_units == 2
    else:
        assert basket.items[0].best_offer is None and basket.split_missing_items == ["яблоки"]


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices", "R-COMPARE-BASKET.lines", "R-COMPARE-UNIT-PRICE.offer-fields")
@pytest.mark.parametrize(
    ("fields", "weighted", "amount", "rate"),
    [
        pytest.param({"weight_data": {"price_per_kg": 230}}, True, None, 230, id="native-rate"),
        pytest.param({"weight_data": {"quantim_value_g": 0}}, True, None, None, id="zero-step"),
        pytest.param({"name": "Яблоки на развес"}, True, None, None, id="weighed-title"),
        pytest.param({"weight_data": {"quantim_value_g": 500}}, True, 500, 200, id="native-step"),
        pytest.param({}, False, 500, 200, id="fixed-pack"),
    ],
)
async def test_eda_display_weight_preserves_only_proven_amounts(monkeypatch, fields, weighted, amount, rate):
    raw = {"weight": "500 г", **fields}
    _shop(monkeypatch, "yandex_eda", raw, raw)
    shop = server.SOURCES["yandex_eda"]
    page = await shop.yandex_eda_search("яблоки", place_slug="shop_a")
    (item,) = page.items
    card = await shop.yandex_eda_card(item.card_handle)
    for product in (item, card):
        assert product.weight_text == "500 г" and product.is_weighted is weighted
        assert product.price_rub == 100 and product.in_stock == 2 and product.is_available is True
        assert (product.pack_amount, product.pack_unit) == (amount, "g" if amount else None)
        assert (product.unit_price_rub, product.unit_price_unit) == (rate, "₽/кг" if rate else None)
    result = await server.compare_prices(
        "яблоки", sources=["yandex_eda"], eur_rub_rate=100, options={"location": {"stores": {"yandex_eda": "shop_a"}}}
    )
    (offer,) = result.offers
    assert "500 г" in offer.title and offer.price_rub == 100 and offer.in_stock is True
    assert offer.package_quantity == (amount / 1000 if amount else None)
    assert (offer.unit_price_rub, offer.unit_price_unit) == (rate, "kg" if rate else None)


@pytest.mark.req(
    "R-YANDEX-EDA-CONNECTOR.prices",
    "R-COMPARE-UNIT-PRICE.offer-fields",
    "R-COMPARE-BASKET.lines",
    "R-OFFER-FRESHNESS.verification",
)
@pytest.mark.parametrize(
    ("weight_data", "step", "rate"),
    [
        pytest.param({"quantum_value_g": 250}, 0.25, 400, id="per-step"),
        pytest.param({"quantim_value_g": 250.0, "price_per_kg": 399}, 0.25, 399, id="quoted-rate"),
        pytest.param({"quantum_value_g": 250.5}, None, None, id="fractional-step"),
        pytest.param({"quantim_value_g": 250, "quantum_value_g": 500}, None, None, id="conflicting-steps"),
        pytest.param({"quantum_value_g": ".5"}, None, None, id="leading-decimal"),
        pytest.param({"quantim_value_g": "~250"}, None, None, id="approximate-step"),
        pytest.param({"quantum_value_g": "2×50", "quantim_value_g": 250}, None, None, id="expression-not-grams"),
        pytest.param({"quantum_value_g": "2 50"}, None, None, id="broken-grouping"),
    ],
)
async def test_eda_rate_and_basket_follow_the_selling_quantum(monkeypatch, weight_data, step, rate):
    """A 500 g label is neither the priced step nor a reason to override a quoted rate."""
    raw = {"weight": "500 г", "weight_data": weight_data}
    _shop(monkeypatch, "yandex_eda", raw, raw)
    args = {
        "sources": ["yandex_eda"],
        "eur_rub_rate": 100,
        "options": {
            "location": {"stores": {"yandex_eda": "shop_a"}},
            "freshness": {"verify_before_recommendation": True},
        },
    }
    (offer,) = (await server.compare_prices("яблоки", sort_by="unit_price", **args)).offers
    assert "500 г" in offer.title and offer.price_rub == 100
    assert (offer.sale_terms.step_kg, offer.package_quantity) == (step, step)
    assert (offer.unit_price_rub, offer.unit_price_unit) == (rate, "kg" if rate is not None else None)
    assert offer.freshness.price_verified is (step is not None)

    items = [{"query": "яблоки", "quantity": 0.5, "unit": "kg"}, {"query": "чай", "quantity": 1, "unit": "package"}]
    basket = await server.compare_basket(items, **args)
    if step is None:
        assert basket.items[0].best_offer is None and basket.split_missing_items == ["яблоки"]
    else:
        purchase = basket.items[0].best_offer.purchase
        assert (purchase.sale_units, purchase.purchased_quantity, purchase.line_total_rub) == (2, 0.5, 200)


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-UNIT-PRICE.offer-fields", "R-COMPARE-BASKET.freshness")
@pytest.mark.parametrize(("listed", "returned"), [(399, 401), (399, None), (None, 399)])
async def test_eda_card_cannot_verify_a_different_rate(monkeypatch, listed, returned):
    """A new card may confirm stock but contradict the rate used for the original ranking."""

    def quote(rate):
        terms = {"quantum_value_g": 250}
        if rate is not None:
            terms["price_per_kg"] = rate
        return {"weight": "500 г", "weight_data": terms}

    _shop(monkeypatch, "yandex_eda", quote(listed), quote(returned))
    args = {
        "sources": ["yandex_eda"],
        "eur_rub_rate": 100,
        "in_stock_only": True,
        "options": {
            "location": {"stores": {"yandex_eda": "shop_a"}},
            "freshness": {"verify_before_recommendation": True},
        },
    }
    result = await server.compare_prices("яблоки", sort_by="unit_price", **args)
    (offer,) = result.offers
    assert (offer.price_rub, offer.package_quantity, offer.unit_price_rub) == (100, 0.25, listed or 400)
    assert offer.freshness.verification_status == "verification_mismatch"
    assert not offer.freshness.price_verified and offer.freshness.stock_verified
    assert result.cheapest is None and result.cheapest_comparable is None

    items = [{"query": "яблоки", "quantity": 0.5, "unit": "kg"}, {"query": "чай", "quantity": 1, "unit": "package"}]
    basket = await server.compare_basket(items, **args)
    assert basket.split_missing_items == ["яблоки"] and basket.split_basket_total_rub == 50
    assert basket.items[0].best_offer is None and basket.best_single_store_total_rub is None


@pytest.mark.req(
    "R-YANDEX-EDA-CONNECTOR.prices", "R-COMPARE-CONDITIONAL-PRICE.adapters", "R-COMPARE-UNIT-PRICE.sort-by"
)
@pytest.mark.parametrize(
    "badge",
    [
        {"type": "first_order", "text": "Цена 50 ₽ только на первый заказ + 10 баллов"},
        {"meta": {"type": "ya_pay"}, "text": "Цена с Я.Пэй + кешбэк"},
        {"type": "yandex_plus", "payload": {"text": {"value": "Цена с Плюсом и 10 баллов"}}},
    ],
)
async def test_eda_cashback_cannot_hide_a_conditional_price(monkeypatch, badge):
    """Cashback in a price badge does not make the conditional step or its rate everyday."""
    raw = {
        "weight": "125 г",
        "weight_data": {"quantum_value_g": 250, "price_per_kg": 400, "promo_price_per_kg": 200},
        "promoPrice": 50,
        "badges": [badge],
        "cashback": 10,
    }
    _shop(monkeypatch, "yandex_eda", raw, raw)
    result = await server.compare_prices(
        "яблоки",
        sources=["yandex_eda"],
        sort_by="unit_price",
        eur_rub_rate=100,
        options={"location": {"stores": {"yandex_eda": "shop_a"}}, "freshness": {"verify_before_recommendation": True}},
    )
    (offer,) = result.offers
    assert (offer.price_rub, offer.unit_price_rub, offer.package_quantity) == (100, 400, 0.25)
    assert offer.price_with_subscription_rub == 50 and offer.freshness.price_verified
    assert result.cheapest_comparable.price_rub == 100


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
