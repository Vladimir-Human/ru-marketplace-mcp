"""Pure offline parser tests for Pyaterochka (5ka.ru) on real captured fixtures.

START_MODULE_CONTRACT
PURPOSE: Check store identifiers, displayed price roles, complete qualifications and sale units.
SCOPE: Offline fixture replays and isolated malformed inputs; no transport.
DEPENDS: pyaterochka_connector.parser; stdlib copy, json, pathlib; pytest.
LINKS: M-PYATEROCHKA-PARSER; R-PYATEROCHKA-CONNECTOR; R-NO-FABRICATION.
KEYWORDS: Х5 Клуб, cart threshold, rebate, card signature.
END_MODULE_CONTRACT
START_MODULE_MAP
  _load: Read the captured product or search payload.
  test_*: Validate identifiers, search rows, card prices and invalid inputs through the public parsers.
END_MODULE_MAP
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from pyaterochka_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------- ID / URL validation ----


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("4333821", "4333821"),
        ("  809  ", "809"),
        ("https://5ka.ru/product/moloko-lebedyanmoloko-3-2-bzmzh--4333821/", "4333821"),
        ("https://www.5ka.ru/product/--3485660/", "3485660"),
        ("/product/syr-natura--4282139/", "4282139"),
    ],
)
@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.hosts-and-ids")
def test_extract_product_id_accepts_valid_plu_and_allowed_hosts(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "0",
        "000123",
        "-4333821",
        "abc",
        "9" * 20,
        "https://evil.com/product/milk--4333821/",
        "https://5ka.ru.evil.com/product/milk--4333821/",
        "https://evil.com@5ka.ru/product/milk--4333821/",
        "https://5ka.ru/product/../../api/orders--4333821/",
        "https://5ka.ru/product/%2e%2e/milk--4333821/",
        "https://5ka.ru/product/milk--4333821/\r\nX-Injected: 1",
        "file:///etc/passwd--4333821",
        "javascript:alert(1)--4333821",
        "https://5ka.ru/api/orders/v3/orders/4333821",
        "https://5d.5ka.ru/api/catalog/v2/stores/35XY/products/4282139",
        "https://5d.5ka.ru/product/--4282139/",
        "https://5ka.ru./product/--4333821/",
        "https://5ka.ru:8443/product/--4333821/",
        "http://5ka.ru:8080/product/--4333821/",
        "http://5ka.ru:443/product/--4333821/",
    ],
)
@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.hosts-and-ids")
def test_extract_product_id_rejects_malformed_offhost_and_traversal(bad: str) -> None:
    assert parser.extract_product_id(bad) is None


# ---------------------------------------------------------- Search fixture parsing ----


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices")
def test_parse_search_milk_fixture_matches_ground_truth_and_separates_multibuy() -> None:
    data = _load("search_milk.json")
    items = parser.parse_search_products(data)
    assert len(items) == 4

    # 1. Regular milk 1.4 л (orange_loyalty_points=70 MUST NOT leak into prices!)
    m0 = items[0]
    assert m0.product_id == "4333821"
    assert m0.title == "Молоко Лебедяньмолоко 3.2% БЗМЖ"
    assert m0.price_rub == 159.99
    assert m0.old_price_rub is None
    assert m0.card_price_rub is None
    assert m0.promo_condition is None
    assert m0.unit == "шт"
    assert m0.is_weighted is False
    assert m0.volume_ml == 1400
    assert m0.weight_g is None
    assert m0.rating == 4.95
    assert m0.review_count == 11863
    assert m0.is_available is True
    assert m0.url == "https://5ka.ru/product/--4333821/"
    assert m0.image_url and m0.image_url.startswith("https://catalog-images.x5static.net/")

    # 2. Regular 930 мл
    m1 = items[1]
    assert m1.product_id == "4089125"
    assert m1.price_rub == 84.99
    assert m1.volume_ml == 930
    assert m1.card_price_rub is None

    # 3. Multi-buy "% от 3 шт" (99.99 regular, 82.99 conditional -> NEVER promoted into price_rub)
    m2 = items[2]
    assert m2.product_id == "4395494"
    assert m2.price_rub == 99.99
    assert m2.old_price_rub is None
    assert m2.card_price_rub == 82.99
    assert m2.promo_condition == "от 3 шт"
    assert m2.volume_ml == 970

    # 4. Unconditional discount (94.99 vs old 119.99) + conditional multi-buy (76.78 от 3 шт)
    m3 = items[3]
    assert m3.product_id == "3485660"
    assert m3.price_rub == 94.99
    assert m3.old_price_rub == 119.99
    assert m3.card_price_rub == 76.78
    assert m3.promo_condition == "от 3 шт"
    assert m3.volume_ml == 925


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices", "R-NO-FABRICATION")
def test_x5_labels_do_not_erase_a_cart_threshold_or_an_unclear_minimum() -> None:
    product = _load("search_milk.json")["products"][2]
    product["cpd_labels"] = [{"label": "Х5 Клуб"}]
    prices = product["prices"]
    prices["cpd_promo_price_from_sum_cart"] = prices.pop("cpd_promo_price")
    (item,) = parser.parse_search_products({"products": [product]})
    assert item.price_rub == 99.99 and item.card_price_rub == 82.99
    assert item.promo_condition == "Х5 Клуб; от 3 шт; от суммы корзины"

    prices["cpd_promo_price"] = prices.pop("cpd_promo_price_from_sum_cart")
    for minimum in (True, -1, 2.5, "2 или 3", 10**20):
        product["promo"]["rebate"]["units_to_activate"] = minimum
        (ambiguous,) = parser.parse_search_products({"products": [product]})
        assert "минимальное количество не уточнено" in ambiguous.promo_condition


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices", "R-NO-FABRICATION")
def test_card_signature_does_not_replace_the_other_x5_conditions() -> None:
    product = _load("card_promo_multibuy.json")
    product["cpd_labels"] = [{"label": "Х5 Клуб"}]
    card, warnings = parser.parse_card_product(
        product, requested_id="3485660", canonical_url="https://5ka.ru/product/--3485660/", tier="cdp"
    )
    assert warnings == []
    assert card.price_rub == 94.99 and card.card_price_rub == 76.78
    assert card.promo_condition == "Х5 Клуб; от 3 шт"


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.empty")
def test_parse_search_empty_fixture_returns_empty_list() -> None:
    data = _load("search_empty.json")
    assert parser.parse_search_products(data) == []


# ---------------------------------------------------------- Card fixture parsing ----


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices")
def test_parse_card_milk_fixture_extracts_regular_price_brand_and_nutrients() -> None:
    data = _load("card_milk.json")
    card, warnings = parser.parse_card_product(
        data, requested_id="4333821", canonical_url="https://5ka.ru/product/--4333821/", tier="cdp"
    )
    assert warnings == []
    assert card.product_id == "4333821"
    assert card.title == "Молоко Лебедяньмолоко 3.2% БЗМЖ"
    assert card.brand == "Лебедяньмолоко"
    assert card.price_rub == 159.99
    assert card.old_price_rub is None
    assert card.card_price_rub is None
    assert card.unit == "шт"
    assert card.is_weighted is False
    assert card.volume_ml == 1400
    assert card.weight_g == 1400
    assert card.rating == 4.95
    assert card.review_count == 11863
    assert card.is_available is True
    assert card.category == "Молоко"
    assert card.ingredients == "цельное молоко, обезжиренное молоко"
    assert card.nutrients["ккал"] == "60.0"


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices")
def test_parse_card_promo_multibuy_never_promotes_from_3_pcs_to_price_rub() -> None:
    data = _load("card_promo_multibuy.json")
    card, warnings = parser.parse_card_product(
        data, requested_id="3485660", canonical_url="https://5ka.ru/product/--3485660/", tier="cdp"
    )
    assert warnings == []
    assert card.product_id == "3485660"
    assert card.price_rub == 94.99
    assert card.old_price_rub == 119.99
    assert card.card_price_rub == 76.78
    assert card.promo_condition == "от 3 шт"
    assert card.volume_ml == 925
    assert card.weight_g == 925
    assert card.brand == "С Нашей Фермы"


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.weighted")
def test_parse_card_cheese_100g_preserves_per_100g_unit_not_per_kg() -> None:
    data = _load("card_cheese_100g.json")
    card, warnings = parser.parse_card_product(
        data, requested_id="4282139", canonical_url="https://5ka.ru/product/--4282139/", tier="cdp"
    )
    assert warnings == []
    assert card.product_id == "4282139"
    assert card.brand == "Natura"
    assert card.price_rub == 89.9
    assert card.old_price_rub == 144.9
    assert card.card_price_rub is None
    assert card.unit == "100 г"
    assert card.is_weighted is True
    assert card.weight_g is None
    assert card.volume_ml is None
    assert card.package_text == "Цена за 100 г"


# ---------------------------------------------------------- Edge / Adversarial tests ----


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices")
def test_oos_clears_all_prices_on_search_and_card() -> None:
    search_data = copy.deepcopy(_load("search_milk.json"))
    search_data["products"][3]["is_available"] = False
    items = parser.parse_search_products(search_data)
    oos = items[3]
    assert oos.is_available is False
    assert oos.price_rub is None
    assert oos.old_price_rub is None
    assert oos.card_price_rub is None

    card_data = copy.deepcopy(_load("card_promo_multibuy.json"))
    card_data["is_available"] = False
    card, warnings = parser.parse_card_product(
        card_data, requested_id="3485660", canonical_url="https://5ka.ru/product/--3485660/", tier="cdp"
    )
    assert card.is_available is False
    assert card.price_rub is None
    assert card.old_price_rub is None
    assert card.card_price_rub is None
    assert warnings == []


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices")
def test_conditional_only_card_and_search_keep_price_rub_none_never_zero() -> None:
    search_item = {
        "plu": 123456,
        "name": "Кофе по карте Х5 Клуб",
        "uom": "шт",
        "is_available": True,
        "prices": {
            "regular": "0",
            "discount": None,
            "cpd_promo_price": "299.99",
            "cpd_promo_price_from_sum_cart": None,
        },
        "cpd_labels": [{"label": "Х5 Клуб"}],
    }
    parsed = parser.parse_search_products({"products": [search_item]})
    assert len(parsed) == 1
    assert parsed[0].price_rub is None
    assert parsed[0].card_price_rub == 299.99
    assert parsed[0].promo_condition == "Х5 Клуб"

    card_only_loyalty = {
        "plu": 123456,
        "name": "Кофе только по карте Х5 Клуб",
        "uom": "шт",
        "is_available": True,
        "prices": [{"value": "299.99", "price_signature": "по карте Х5 Клуб", "placement_type": "promotional_primary"}],
    }
    card, warnings = parser.parse_card_product(
        card_only_loyalty, requested_id="123456", canonical_url="https://5ka.ru/product/--123456/", tier="cdp"
    )
    assert card.price_rub is None
    assert card.card_price_rub == 299.99
    assert any(w.startswith("info:card_price_only:") for w in warnings)


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices")
def test_adversarial_numeric_and_non_string_fields_never_crash_or_leak_repr() -> None:
    malformed = {
        "products": [
            {
                "plu": 777001,
                "name": ["bad", "list"],
                "uom": {"nested": 1},
                "is_available": True,
                "prices": {
                    "regular": "9" * 5000,
                    "discount": float("nan"),
                    "cpd_promo_price": True,
                    "cpd_promo_price_from_sum_cart": -15.0,
                },
                "rating": {"rating_average": -4.9, "rates_count": 10**400},
                "image_links": {"small": ["http://evil.com/a.jpg"]},
            },
            {
                "plu": 777002,
                "name": "Товар с бесконечной ценой",
                "uom": "шт",
                "is_available": True,
                "prices": {"regular": float("inf"), "discount": 0},
            },
        ]
    }
    items = parser.parse_search_products(malformed)
    assert len(items) == 2
    assert items[0].title == "bad"
    assert "[" not in (items[0].title or "")
    assert items[0].price_rub is None
    assert items[0].card_price_rub is None
    assert items[0].rating is None
    assert items[0].review_count is None
    assert items[0].image_url is None
    assert items[1].price_rub is None
    assert items[1].price_rub != 0


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.drift-and-selfcheck")
def test_parse_card_rejects_wrong_or_corrupted_upstream_plu() -> None:
    wrong = copy.deepcopy(_load("card_milk.json"))
    wrong["plu"] = 9999999
    with pytest.raises(ValueError, match="PLU mismatch"):
        parser.parse_card_product(
            wrong, requested_id="4333821", canonical_url="https://5ka.ru/product/--4333821/", tier="cdp"
        )

    corrupted = copy.deepcopy(_load("card_milk.json"))
    corrupted["plu"] = {"nested": 4333821}
    with pytest.raises(ValueError, match="PLU mismatch"):
        parser.parse_card_product(
            corrupted, requested_id="4333821", canonical_url="https://5ka.ru/product/--4333821/", tier="cdp"
        )


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.walls")
def test_is_servicepipe_wall_ignores_non_string_title_containers() -> None:
    assert parser.is_servicepipe_wall({"page_title": {"nested": "servicepipe"}, "page_url": "https://5ka.ru/"}) is False
