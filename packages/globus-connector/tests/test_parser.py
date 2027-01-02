"""Offline pure-parser tests for Globus hypermarket SSR fixtures and edge cases."""

from __future__ import annotations

import copy
import json
import pathlib
from typing import Any

import pytest
from globus_connector import parser

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Captured real SSR search fixtures (regular, loyalty-card, bulk, weighted)
# ---------------------------------------------------------------------------


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-GLOBUS-CONNECTOR.units", "R-NO-FABRICATION")
def test_parse_search_milk_separates_regular_card_and_bulk_prices() -> None:
    html = _read_fixture("search_milk_live.html")
    items, total, total_pages, store_id, warnings = parser.parse_search_html(html)

    assert total == 109
    assert total_pages == 3
    assert store_id == 5011
    assert warnings == []
    assert len(items) == 4

    # 1. Plain regular piece item (900 ml)
    avida = items[0]
    assert avida.product_id == "601152_ST"
    assert avida.title == "Молоко Авида 3,2%, 900мл"
    assert avida.ean == "4607060503241"
    assert avida.price_rub == 99.99
    assert avida.card_price_rub is None
    assert avida.wholesale_price_rub is None
    assert avida.old_price_rub is None
    assert avida.package_type == "piece"
    assert avida.price_unit == "1 шт"
    assert avida.volume_ml == 900
    assert avida.weight_g is None
    assert avida.unit_price_rub == 111.1
    assert avida.unit_price_unit == "л"
    assert avida.in_stock is True
    assert avida.url == "https://www.globus.ru/products/moloko-avida-32-900ml-601152_ST"

    # 2. Loyalty-card promo ('по карте' / 'без карты'): everyday price_rub=196.99, card=176.99
    viola = items[1]
    assert viola.product_id == "713696_ST"
    assert viola.price_rub == 196.99
    assert viola.card_price_rub == 176.99
    assert viola.old_price_rub is None
    assert viola.discount_percent is None
    assert viola.volume_ml == 973
    # Unit price MUST derive from everyday 196.99, never card 176.99
    assert viola.unit_price_rub == 202.46
    assert viola.unit_price_unit == "л"

    # 3. Bulk-tier promo ('от 5ти шт'): single-unit price_rub=193.99, wholesale=164.99 (min 5)
    vkus = items[2]
    assert vkus.product_id == "370163_ST"
    assert vkus.price_rub == 193.99
    assert vkus.card_price_rub is None
    assert vkus.wholesale_price_rub == 164.99
    assert vkus.wholesale_min_qty == 5
    assert vkus.old_price_rub is None
    assert vkus.volume_ml == 870
    assert vkus.unit_price_rub == 222.98

    # 4. Low-regular ('style=special', no card promo): everyday price_rub=155.99
    svit = items[3]
    assert svit.product_id == "331663_ST"
    assert svit.price_rub == 155.99
    assert svit.card_price_rub is None
    assert svit.old_price_rub is None
    assert svit.volume_ml == 1000
    assert svit.unit_price_rub == 155.99


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-GLOBUS-CONNECTOR.units")
def test_parse_search_coffee_distinguishes_online_sale_from_card_and_bulk() -> None:
    html = _read_fixture("search_coffee_live.html")
    items, total, total_pages, store_id, warnings = parser.parse_search_html(html)

    assert total == 175
    assert total_pages == 5
    assert store_id == 5011
    assert warnings == []
    assert len(items) == 3

    # Unconditional online sale (special+regular_crossed, no card): regular 645.99, old 679.99, -5%
    classic = items[0]
    assert classic.product_id == "339373_ST"
    assert classic.price_rub == 645.99
    assert classic.old_price_rub == 679.99
    assert classic.discount_percent == 5
    assert classic.card_price_rub is None
    assert classic.weight_g == 450
    assert classic.unit_price_rub == 1435.53
    assert classic.unit_price_unit == "кг"

    # Card promo: regular 335.99, card 299.99, no unconditional old_price_rub
    strong = items[1]
    assert strong.product_id == "704929_ST"
    assert strong.price_rub == 335.99
    assert strong.card_price_rub == 299.99
    assert strong.old_price_rub is None
    assert strong.weight_g == 225
    assert strong.unit_price_rub == 1493.29

    # Bulk tier ('от 2x шт'): regular 499.99, wholesale 399.99, min_qty=2
    jardin = items[2]
    assert jardin.product_id == "137855_ST"
    assert jardin.price_rub == 499.99
    assert jardin.wholesale_price_rub == 399.99
    assert jardin.wholesale_min_qty == 2
    assert jardin.card_price_rub is None
    assert jardin.weight_g == 250
    assert jardin.unit_price_rub == 1999.96


@pytest.mark.req("R-GLOBUS-CONNECTOR.units", "R-GLOBUS-CONNECTOR.prices", "R-NO-FABRICATION")
def test_parse_search_cheese_preserves_per_100g_deli_and_normalizes_empty_piece_unit() -> None:
    html = _read_fixture("search_cheese_live.html")
    items, total, _total_pages, _store_id, warnings = parser.parse_search_html(html)

    assert total == 24
    assert warnings == []
    assert len(items) == 2

    # Per-100g deli cheese MUST stay explicitly labeled per '100 г' with per-kg unit_price_rub = 959.9
    deli = items[0]
    assert deli.product_id == "862415_KG"
    assert deli.package_type == "weight"
    assert deli.price_unit == "100 г"
    assert deli.price_per == "95,99 ₽ / 100 г"
    assert deli.price_rub == 95.99
    assert deli.weight_g is None
    assert deli.volume_ml is None
    assert deli.unit_price_rub == 959.9
    assert deli.unit_price_unit == "кг"
    assert deli.min_order_qty == 0.3
    assert deli.order_unit == "кг"

    # Packed cheese with trailing space unit_price_text='1 ' & loyalty card
    pack = items[1]
    assert pack.product_id == "918987_ST"
    assert pack.package_type == "piece"
    assert pack.price_unit == "1 шт"
    assert pack.order_unit == "шт"
    assert pack.price_rub == 239.99
    assert pack.card_price_rub == 195.99
    assert pack.weight_g == 180
    assert pack.unit_price_rub == 1333.28
    assert pack.unit_price_unit == "кг"


def test_parse_search_empty_fixture_returns_zero_items() -> None:
    html = _read_fixture("search_empty_live.html")
    items, total, total_pages, store_id, warnings = parser.parse_search_html(html)
    assert items == []
    assert total == 0
    assert total_pages == 0
    assert store_id == 5011
    assert warnings == []


# ---------------------------------------------------------------------------
# Captured real SSR card fixtures (piece + weighted)
# ---------------------------------------------------------------------------


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-GLOBUS-CONNECTOR.units")
def test_parse_card_viola_extracts_card_vs_regular_nutrition_and_specs() -> None:
    html = _read_fixture("card_viola_live.html")
    card, warnings = parser.parse_card_html(html)

    assert warnings == []
    assert card.product_id == "713696_ST"
    assert card.store_id == 5011
    assert card.title == "Молоко Viola UHT 3,2%, 973мл"
    assert card.brand == "Viola"
    assert card.ean == "4640001732669"
    assert card.vendor_code == "713696002"
    assert card.price_rub == 196.99
    assert card.card_price_rub == 176.99
    assert card.old_price_rub is None
    assert card.volume_ml == 973
    assert card.unit_price_rub == 202.46
    assert card.unit_price_unit == "л"
    assert card.in_stock is True
    assert card.stock_max == 84.0
    assert card.ingredients == "цельное молоко, обезжиренное молоко"
    assert card.country == "Россия"
    assert card.producer == "ООО «Виола»"
    assert card.shelf_life == "120 дней"
    assert card.storage_temp == "от +2 до +25 °C"
    assert card.nutrition is not None
    assert card.nutrition.energy_kcal == 60.0
    assert card.nutrition.protein_g == 3.1
    assert card.nutrition.fat_g == 3.2
    assert card.nutrition.carbohydrate_g == 4.7
    assert len(card.specs) >= 8
    assert card.url == "https://www.globus.ru/products/moloko-viola-uht-32-973ml-713696_ST"
    assert card.image_url == "https://image.globus.ru/web/20/67/3902067.jpg"


@pytest.mark.req("R-GLOBUS-CONNECTOR.units", "R-GLOBUS-CONNECTOR.prices")
def test_parse_card_apples_extracts_weighted_per_kg_and_card_price() -> None:
    html = _read_fixture("card_apples_live.html")
    card, warnings = parser.parse_card_html(html)

    assert warnings == []
    assert card.product_id == "549855_KG"
    assert card.title == "Яблоки Медовый хруст, вес"
    assert card.ean == "2060000985910"
    assert card.package_type == "weight"
    assert card.price_unit == "1 кг"
    assert card.price_rub == 186.99
    assert card.card_price_rub == 165.99
    assert card.old_price_rub is None
    assert card.weight_g is None
    assert card.volume_ml is None
    assert card.unit_price_rub == 186.99
    assert card.unit_price_unit == "кг"
    assert card.min_order_qty == 0.5
    assert card.order_step == 0.5
    assert card.order_unit == "кг"
    assert card.in_stock is True
    assert card.country == "Россия"


# ---------------------------------------------------------------------------
# Grocery price truth & adversarial edge cases (R-NO-FABRICATION)
# ---------------------------------------------------------------------------


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-NO-FABRICATION")
def test_card_only_promo_never_leaks_into_everyday_price_rub() -> None:
    raw = {
        "id": "000000000000713696_ST",
        "price": 17699,
        "cost": None,
        "price_representation": {
            "style": "special",
            "main_value": 17699,
            "additional_value": None,
            "comments": ["без карты"],
        },
        "promotions": [{"type": 1, "discount_percent": 10}],
        "badges": [{"type": 4, "display_text": "-10%", "additional_text": "по карте"}],
    }
    pricing, warnings = parser.extract_pricing(raw)
    assert pricing.price_rub is None
    assert pricing.card_price_rub == 176.99
    assert any(w.startswith("card_only_price:") for w in warnings)


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize("card_first", [False, True])
def test_a_lower_bulk_badge_cannot_make_a_card_tier_an_everyday_price(card_first: bool) -> None:
    bulk = {"type": 4, "display_text": "129,00 ₽", "additional_text": "от 3 шт"}
    card = {"type": 4, "display_text": "149,00 ₽", "additional_text": "по карте от 2 шт"}
    raw = {"id": "713696_ST", "active": True, "price": 14900, "cost": None}

    # A card requirement on a genuinely separate lower tier does not apply to the main price.
    separate, _ = parser.extract_pricing({**raw, "price": 19900, "badges": [card]})
    assert (separate.price_rub, separate.card_price_rub) == (199, None)
    assert (separate.wholesale_price_rub, separate.wholesale_min_qty, separate.promotion_scope) == (
        149,
        2,
        "card_and_quantity",
    )

    badges = [card, bulk] if card_first else [bulk, card]
    pricing, warnings = parser.extract_pricing({**raw, "badges": badges})
    assert pricing.price_rub is None
    assert pricing.card_price_rub == 149
    assert (pricing.wholesale_price_rub, pricing.wholesale_min_qty) == (129, 3)
    assert pricing.promotion_scope == "unknown"
    assert any(w.startswith("card_only_price:") for w in warnings)


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize("bad_kopecks", [0, -100, True, False, float("nan"), float("inf"), 10**400, "1234", None])
def test_invalid_zero_or_bool_kopecks_never_fabricates_price(bad_kopecks: Any) -> None:
    raw = {
        "id": "000000000000601152_ST",
        "price": bad_kopecks,
        "cost": None,
        "price_representation": {
            "style": "regular",
            "main_value": bad_kopecks,
            "additional_value": None,
            "comments": [],
        },
    }
    pricing, _warnings = parser.extract_pricing(raw)
    assert pricing.price_rub is None


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-NO-FABRICATION")
def test_explicit_zero_or_invalid_price_representation_never_resurrects_raw_price() -> None:
    # Explicit main_value=0 MUST NOT fall back to raw["price"]
    p_zero, _ = parser.extract_pricing(
        {
            "id": "123_ST",
            "price": 19999,
            "cost": None,
            "price_representation": {"style": "regular", "main_value": 0, "additional_value": None, "comments": []},
        }
    )
    assert p_zero.price_rub is None

    # Explicit invalid main_value MUST NOT fall back to raw["price"]
    p_bad, _ = parser.extract_pricing(
        {
            "id": "123_ST",
            "price": 19999,
            "cost": None,
            "price_representation": {"style": "regular", "main_value": "bad", "additional_value": None, "comments": []},
        }
    )
    assert p_bad.price_rub is None

    # Card promo with explicit additional_value=0 MUST NOT fall back to raw["cost"]
    p_card_zero, w_card_zero = parser.extract_pricing(
        {
            "id": "124_ST",
            "price": 17699,
            "cost": 19699,
            "price_representation": {
                "style": "special",
                "main_value": 17699,
                "additional_value": 0,
                "comments": ["без карты"],
            },
        }
    )
    assert p_card_zero.price_rub is None
    assert p_card_zero.card_price_rub == 176.99
    assert any(w.startswith("card_only_price:") for w in w_card_zero)

    # Presence-based fallback still works when main_value/additional_value is absent or None
    p_absent, _ = parser.extract_pricing(
        {
            "id": "125_ST",
            "price": 15000,
            "cost": None,
            "price_representation": {"style": "regular", "main_value": None, "additional_value": None, "comments": []},
        }
    )
    assert p_absent.price_rub == 150.0


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-NO-FABRICATION")
def test_conflicting_old_card_and_wholesale_prices_are_dropped_with_warnings() -> None:
    # Old price <= price
    p_sale, w_sale = parser.extract_pricing(
        {
            "id": "123_ST",
            "price": 20000,
            "cost": 15000,
            "price_representation": {
                "style": "special+regular_crossed",
                "main_value": 20000,
                "additional_value": 15000,
                "comments": [],
            },
        }
    )
    assert p_sale.price_rub == 200.0
    assert p_sale.old_price_rub is None
    assert any(w.startswith("discount_conflict:") for w in w_sale)

    # Card price >= everyday price
    p_card, w_card = parser.extract_pricing(
        {
            "id": "124_ST",
            "price": 25000,
            "cost": 20000,
            "price_representation": {
                "style": "special",
                "main_value": 25000,
                "additional_value": 20000,
                "comments": ["без карты"],
            },
        }
    )
    assert p_card.price_rub == 200.0
    assert p_card.card_price_rub is None
    assert any(w.startswith("card_price_conflict:") for w in w_card)

    # Wholesale price >= single-unit price
    p_bulk, w_bulk = parser.extract_pricing(
        {
            "id": "125_ST",
            "price": 10000,
            "cost": None,
            "badges": [{"type": 4, "display_text": "120,00 ₽", "additional_text": "от 3x шт"}],
        }
    )
    assert p_bulk.price_rub == 100.0
    assert p_bulk.wholesale_price_rub is None
    assert p_bulk.wholesale_min_qty is None
    assert any(w.startswith("wholesale_price_conflict:") for w in w_bulk)


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-NO-FABRICATION")
def test_out_of_stock_clears_stale_card_and_search_prices_to_none() -> None:
    # Card with stale non-zero regular + card prices MUST clear all prices when inactive / zero stock
    nd_card = copy.deepcopy(parser.extract_next_data(_read_fixture("card_viola_live.html")))
    for q in nd_card["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "product-detail":
            prod = q["state"]["data"]["data"]["product"]
            prod["active"] = False
            prod["quantity_max"] = 0
            # Keep stale upstream price=17699 / cost=19699 intact to prove clearing!
    card_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd_card)}</script>'
    card, card_warnings = parser.parse_card_html(card_html)
    assert card.in_stock is False
    assert card.price_rub is None
    assert card.card_price_rub is None
    assert card.wholesale_price_rub is None
    assert card.old_price_rub is None
    assert card.unit_price_rub is None
    assert card.unit_price_unit is None
    assert card_warnings == ["info:out_of_stock: Globus product is out of stock (prices cleared)"]

    # Search item with quantity_max=0 MUST clear stale non-zero regular/card/wholesale/unit prices
    nd_search = copy.deepcopy(parser.extract_next_data(_read_fixture("search_milk_live.html")))
    for q in nd_search["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "catalog-search-result":
            for it in q["state"]["data"]["pages"][0]["data"]["products"]["items"]:
                it["quantity_max"] = 0
    search_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd_search)}</script>'
    items, _total, _pages, _store, search_warnings = parser.parse_search_html(search_html)
    assert len(items) == 4
    assert search_warnings == []
    for it in items:
        assert it.in_stock is False
        assert it.price_rub is None
        assert it.card_price_rub is None
        assert it.wholesale_price_rub is None
        assert it.old_price_rub is None
        assert it.unit_price_rub is None
        assert it.unit_price_unit is None


def test_non_string_container_fields_never_leak_python_repr() -> None:
    nd = copy.deepcopy(parser.extract_next_data(_read_fixture("card_viola_live.html")))
    for q in nd["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "product-detail":
            prod = q["state"]["data"]["data"]["product"]
            prod["brand"] = {"name": ["Viola", "Extra"]}
            prod["vendor_code"] = {"code": ["713696"]}
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script>'
    card, _warnings = parser.parse_card_html(html)
    assert "[" not in (card.brand or "")
    assert "[" not in (card.vendor_code or "")


def test_nutrition_preserves_explicit_zero_string_values() -> None:
    out = parser._parse_nutrition({"energy": "0", "protein": "0.0", "fat": "0", "carbohydrate": "10,5"})
    assert out is not None
    assert out.energy_kcal == 0.0
    assert out.protein_g == 0.0
    assert out.fat_g == 0.0
    assert out.carbohydrate_g == 10.5


# ---------------------------------------------------------------------------
# Strict host/ID/redirect validation (R-NAV-HOSTS.invariant)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("713696_ST", ("id", "713696_ST")),
        ("000000000000713696_ST", ("id", "713696_ST")),
        ("549855_kg", ("id", "549855_KG")),
        (
            "https://www.globus.ru/products/moloko-viola-uht-32-973ml-713696_ST/",
            ("path", "/products/moloko-viola-uht-32-973ml-713696_ST"),
        ),
        (
            "https://online.globus.ru/products/moloko-avida-32-900ml-601152_ST",
            ("path", "/products/moloko-avida-32-900ml-601152_ST"),
        ),
        (
            "globus.ru/products/yabloki-medovyj-xrust-ves-549855_KG/",
            ("path", "/products/yabloki-medovyj-xrust-ves-549855_KG"),
        ),
    ],
)
def test_parse_product_input_accepts_valid_ids_and_globus_urls(raw: str, expected: tuple[str, str]) -> None:
    assert parser.parse_product_input(raw) == expected


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation", "R-NAV-HOSTS.invariant")
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "0_ST",
        "abc_ST",
        "713696_XX",
        "https://example.com/products/moloko-713696_ST",
        "https://www.globus.ru@example.com/products/moloko-713696_ST",
        "https://www.globus.ru.evil.com/products/moloko-713696_ST",
        "https://www.globus.ru./products/moloko-713696_ST",
        "https://www.globus.ru:8443/products/moloko-713696_ST",
        "http://127.0.0.1:9222/products/moloko-713696_ST",
        "file:///etc/passwd",
        "//www.globus.ru/products/moloko-713696_ST",
        "https://www.globus.ru/products/../personal/orders",
        "https://www.globus.ru/products/%2e%2e/personal",
        "https://www.globus.ru/search?q=milk",
        "https://www.globus.ru/products/a/b",
        "https://www.globus.ru/products/x\r\nX-Injected: 1",
    ],
)
def test_parse_product_input_rejects_malformed_and_foreign_inputs(bad: str) -> None:
    assert parser.parse_product_input(bad) is None


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation", "R-NAV-HOSTS.invariant")
def test_validate_redirect_path_enforces_host_path_and_expected_id() -> None:
    assert (
        parser.validate_redirect_path("/products/moloko-viola-uht-32-973ml-713696_ST/", expected_id="713696_ST")
        == "/products/moloko-viola-uht-32-973ml-713696_ST"
    )
    assert parser.validate_redirect_path("/products/713696_ST/", expected_id="713696_ST") == "/products/713696_ST"
    assert parser.validate_redirect_path("/products/evil713696_ST", expected_id="713696_ST") is None
    assert parser.validate_redirect_path("/products/moloko-9991_ST", expected_id="1_ST") is None
    assert (
        parser.validate_redirect_path("https://www.globus.ru./products/moloko-713696_ST", expected_id="713696_ST")
        is None
    )
    assert (
        parser.validate_redirect_path("https://www.globus.ru:8443/products/moloko-713696_ST", expected_id="713696_ST")
        is None
    )
    assert parser.validate_redirect_path("https://evil.com/products/x-713696_ST", expected_id="713696_ST") is None
    assert parser.validate_redirect_path("//evil.com/products/x-713696_ST", expected_id="713696_ST") is None
    assert parser.validate_redirect_path("/products/other-999999_ST", expected_id="713696_ST") is None
    assert parser.validate_redirect_path("/personal/orders", expected_id="713696_ST") is None
