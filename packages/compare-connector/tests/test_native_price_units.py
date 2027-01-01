"""Native selling units and package evidence at the public comparison boundary.

START_MODULE_CONTRACT
PURPOSE: Distinguish a rate from a pack price and reject unsupported fixed pack sizes.
SCOPE: Local synthetic JSON only, replacing the two native fetches, not parsing or ranking.
DEPENDS: compare_connector.server, compare_connector.basket_lines, pytest.
LINKS: M-COMPARE-ADAPTERS-VERTICALS; M-AUCHAN-PARSER; M-ADAPTERS-GROCERY; M-COMPARE-UNIT-PRICE;
       M-COMPARE-BASKET; R-DOMLENTA-CONNECTOR.prices; R-AUCHAN-CONNECTOR.prices;
       R-COMPARE-UNIT-PRICE.offer-fields; R-COMPARE-UNIT-PRICE.sort-by; R-COMPARE-BASKET.lines.
KEYWORDS: KGM, LTR, ST, range endpoint, package_display.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_domlenta_*: One title and price, different selling units and winners.
  test_auchan_*: Isolate packaging from the name, with a separate valid basket line.
END_MODULE_MAP
"""

import pytest
from compare_connector import server
from compare_connector.basket_lines import BasketLine, quote_line


@pytest.mark.req(
    "R-DOMLENTA-CONNECTOR.prices",
    "R-COMPARE-UNIT-PRICE.offer-fields",
    "R-COMPARE-UNIT-PRICE.sort-by",
    "R-COMPARE-BASKET.lines",
)
@pytest.mark.parametrize(
    ("uom", "label", "unit", "rate", "winner"),
    [
        ("KGM", "кг", "kg", 100, "101"),
        ("ST", "кг", "kg", 20, "100"),
        ("LTR", "л", "l", 100, "101"),
        ("ST", "л", "l", 20, "100"),
    ],
)
async def test_domlenta_price_basis_controls_unit_ranking(monkeypatch, uom, label, unit, rate, winner):
    async def fetch(*args, **kwargs):
        common = {"uom": uom, "qty": 5, "is_active": True}
        rows = [
            {**common, "product_id": 100, "id": 200, "name": f"Клей 5 {label}", "price": 10000},
            {**common, "product_id": 101, "id": 201, "name": f"Клей 1 {label}", "price": 7000},
        ]
        return {"data": rows}, False

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server.SOURCES["domlenta"], "_fetch_offers_json", fetch)
    result = await server.compare_prices("Клей", sources=["domlenta"], sort_by="unit_price")
    big, small = sorted(result.offers, key=lambda row: row.product_id)
    assert (big.price_rub, big.unit_price_rub, big.unit_price_unit, big.package_quantity) == (100, rate, unit, 5)
    assert (small.price_rub, small.unit_price_rub, small.unit_price_unit) == (70, 70, unit)
    assert result.cheapest.product_id == result.cheapest_comparable.product_id == winner
    shelf = await server.compare_prices("Клей", sources=["domlenta"])
    assert shelf.cheapest.product_id == "101"
    # A price denominator does not prove an order increment.
    purchase = quote_line(BasketLine(query="Клей", quantity=5, unit=unit), big, use_online_tiers=False)
    if uom == "ST":
        assert purchase is not None and purchase.line_total_rub == 100
    else:
        assert purchase is None


@pytest.mark.req(
    "R-AUCHAN-CONNECTOR.prices", "R-COMPARE-BASKET.lines", "R-COMPARE-UNIT-PRICE.offer-fields", "R-NO-FABRICATION"
)
@pytest.mark.parametrize(
    ("title", "display", "exact"),
    [
        ("Молоко", "900–1000 мл", False),
        ("Молоко", "0,9…1 л", False),
        ("Молоко", "900 мл – 1000 мл", False),
        ("Молоко", "до 1000 мл", False),
        ("Молоко", "1000 мл и более", False),
        ("Молоко", "около 1000 мл", False),
        ("Молоко", "900 мл / 1000 мл", False),
        ("Молоко 900–1000 мл", "", False),
        ("Молоко 900–1000 мл", "1 л", False),
        ("Молоко около 1 л", "1 л", False),
        ("Молоко 1 л", "900–1000 мл", False),
        ("Молоко 1 л", "900 мл", False),
        ("Молоко", "", False),
        ("Молоко", "1000 мл", True),
        ("Молоко", "1 л (1000 мл)", True),
        ("Молоко 1 л", "", True),
        ("Молоко 1 л", "1000 мл", True),
        ("Молоко 2 × 500 мл", "1 л", True),
        ("Молоко 500 мл × 2", "1 л", True),
    ],
)
async def test_auchan_only_an_unambiguous_measure_can_price_a_litre(monkeypatch, title, display, exact):
    async def fetch(*args, json_body, **kwargs):
        row = {"code": "milk", "name": title, "package_display": display, "price": {"per": "item", "value": 119.99}}
        if json_body["query"] == "чай":
            row = {"code": "tea", "name": "Чай", "package_display": "100 г", "price": {"per": "item", "value": 50}}
        return {"items": [{**row, "stock": {"qty": 10, "storeId": 18}}]}

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    native = server.SOURCES["auchan"]
    monkeypatch.setattr(native, "_fetch_json", fetch)
    milk = (await native.auchan_search(query="молоко")).items[0]
    lines = [{"query": "молоко", "quantity": 1000, "unit": "ml"}, {"query": "чай", "quantity": 100, "unit": "g"}]
    basket = await server.compare_basket(items=lines, sources=["auchan"])
    assert basket.items[1].best_offer.purchase.line_total_rub == 50
    chosen = basket.items[0].best_offer
    assert (chosen is not None) is exact
    assert basket.split_complete is exact
    assert milk.price_rub == 119.99 and milk.package_display == display
    if exact:
        assert milk.volume_ml == 1000 and milk.unit_price_rub == 119.99
        assert chosen.purchase.line_total_rub == 119.99 and chosen.purchase.estimated is False
        assert basket.best_single_store_total_rub == 169.99
    else:
        assert milk.volume_ml is milk.weight_g is milk.unit_price_rub is None
        assert basket.best_single_store_total_rub is None
        result = await server.compare_prices("молоко", sources=["auchan"], sort_by="unit_price")
        offer = result.offers[0]
        assert offer.price_rub == 119.99 and offer.title == title
        assert offer.package_quantity is offer.unit_price_rub is None
