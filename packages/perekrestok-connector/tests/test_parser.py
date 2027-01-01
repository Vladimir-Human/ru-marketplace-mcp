"""Offline parser tests for Perekrestok (perekrestok.ru).

START_MODULE_CONTRACT
PURPOSE: Check native product fields and price roles through search and card parsing.
SCOPE: Committed fixtures and controlled inputs; no transport.
DEPENDS: perekrestok_connector.parser, pytest, copy, json, pathlib.
LINKS: M-PEREKRESTOK-PARSER; R-PEREKRESTOK-CONNECTOR; R-PEREKRESTOK-CONNECTOR.prices; R-NO-FABRICATION.
KEYWORDS: struck price, code waivers, mixed restrictions, loyalty.
END_MODULE_CONTRACT
START_MODULE_MAP
  _load: Read a committed fixture.
  _assert_search_and_card_prices: Check both native surfaces for a given price tag.
  test_each_required_code_survives_a_neighboring_waiver: Contrast mixed code clauses with genuine ordinary sales.
  test_*: Exercise identifiers, metadata, prices, availability and malformed inputs.
END_MODULE_MAP
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from perekrestok_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------- ID / URL validation ----


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2059346", "2059346"),
        ("  3757  ", "3757"),
        ("https://www.perekrestok.ru/product/moloko-domik-v-derevne-sterilizovannoe-3-2-950g--2059346", "2059346"),
        ("https://perekrestok.ru/product/--3757", "3757"),
        ("https://www.perekrestok.ru/cat/0/p/moloko-2059346", "2059346"),
        ("https://www.perekrestok.ru/api/customer/1.4.1.0/catalog/product/plu2059346", "2059346"),
        ("/product/banany--3757", "3757"),
    ],
)
@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.hosts-and-ids")
def test_extract_product_id_accepts_valid_plu_and_allowed_hosts(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "0",
        "003757",
        "-3757",
        "abc",
        "9" * 20,
        "https://evil.com/product/banany--3757",
        "https://perekrestok.ru.evil.com/product/banany--3757",
        "https://evil.com@www.perekrestok.ru/product/banany--3757",
        "https://www.perekrestok.ru/product/../../api/orders--3757",
        "https://www.perekrestok.ru/product/%2e%2e/banany--3757",
        "https://www.perekrestok.ru/product/banany--3757\r\nX-Injected: 1",
        "file:///etc/passwd--3757",
        "https://www.perekrestok.ru/api/customer/1.4.1.0/user/profile/3757",
        "https://api.perekrestok.ru/api/customer/1.4.1.0/catalog/product/plu2059346",
        "https://api.perekrestok.ru/product/--2059346",
        "https://www.perekrestok.ru./product/--2059346",
        "https://www.perekrestok.ru:8443/product/--2059346",
        "http://perekrestok.ru:8080/product/--2059346",
        "http://perekrestok.ru:443/product/--2059346",
    ],
)
@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.hosts-and-ids")
def test_extract_product_id_rejects_malformed_offhost_and_traversal(bad: str) -> None:
    assert parser.extract_product_id(bad) is None


# ---------------------------------------------------------- Search fixture parsing ----


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices")
def test_parse_search_coffee_fixture_converts_kopecks_ratings_and_weights() -> None:
    data = _load("search_coffee.json")
    items, has_next = parser.parse_search_feed(data)
    assert len(items) == 3
    assert has_next is True

    c0 = items[0]
    assert c0.product_id == "4332739"
    assert c0.title == "Кофе Verle Mix натуральный жареный молотый в фильтр-пакетах, 66г"
    assert c0.price_rub == 299.99
    assert c0.old_price_rub == 499.99
    assert c0.card_price_rub is None
    assert c0.unit == "шт"
    assert c0.is_weighted is False
    assert c0.weight_g == 66
    assert c0.volume_ml is None
    assert c0.rating == 4.88
    assert c0.rating_count == 1360
    assert c0.review_count == 153
    assert c0.is_available is True
    assert (
        c0.url
        == "https://www.perekrestok.ru/product/kofe-verle-mix-naturalnyj-zarenyj-molotyj-v-filtr-paketah-66g--4332739"
    )
    assert c0.image_url and c0.image_url.startswith("https://tsx.x5static.net/i/400x400-fit/")


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.weighted")
def test_parse_search_bananas_fixture_preserves_weighted_kg_and_quantum_step() -> None:
    data = _load("search_bananas.json")
    items, has_next = parser.parse_search_feed(data)
    assert len(items) == 2
    assert has_next is False

    b0 = items[0]
    assert b0.product_id == "3757"
    assert b0.title == "Бананы"
    assert b0.price_rub == 159.99
    assert b0.old_price_rub is None
    assert b0.unit == "кг"
    assert b0.is_weighted is True
    assert b0.weight_g is None
    assert b0.package_text == "цена за 1 кг (шаг 500 г)"
    assert b0.rating == 4.92
    assert b0.is_available is True


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.empty")
def test_parse_search_empty_fixture_returns_empty_list() -> None:
    data = _load("search_empty.json")
    items, has_next = parser.parse_search_feed(data)
    assert items == []
    assert has_next is False


# ---------------------------------------------------------- Card fixture parsing ----


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices")
def test_parse_card_milk_fixture_extracts_brand_weight_volume_and_features() -> None:
    data = _load("card_milk.json")
    card, warnings = parser.parse_card_payload(data, requested_id="2059346", tier="cdp")
    assert warnings == []
    assert card.product_id == "2059346"
    assert card.title == "Молоко Домик в деревне стерилизованное 3.2% , 950г"
    assert card.brand == "Домик в деревне"
    assert card.price_rub == 99.99
    assert card.old_price_rub == 129.99
    assert card.card_price_rub is None
    assert card.unit == "шт"
    assert card.is_weighted is False
    assert card.weight_g == 950
    assert card.volume_ml == 925
    assert card.rating == 4.94
    assert card.rating_count == 25831
    assert card.review_count == 535
    assert card.is_available is True
    assert card.category == "Молоко"
    assert card.features.get("Страна") == "Россия"


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.weighted")
def test_parse_card_bananas_fixture_preserves_weighted_kg_honestly() -> None:
    data = _load("card_bananas.json")
    card, warnings = parser.parse_card_payload(data, requested_id="3757", tier="cdp")
    assert warnings == []
    assert card.product_id == "3757"
    assert card.title == "Бананы"
    assert card.price_rub == 159.99
    assert card.unit == "кг"
    assert card.is_weighted is True
    assert card.weight_g is None
    assert card.package_text == "цена за 1 кг (шаг 500 г)"
    assert card.image_url and card.image_url.startswith("https://tsx.x5static.net/i/800x800-fit/")


# ---------------------------------------------------------- Edge / Adversarial tests ----


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices")
def test_oos_clears_all_prices_on_search_and_card() -> None:
    feed = copy.deepcopy(_load("search_coffee.json"))
    feed["content"]["items"][0]["balanceState"] = "none"
    items, _ = parser.parse_search_feed(feed)
    assert items[0].is_available is False
    assert items[0].price_rub is None
    assert items[0].old_price_rub is None
    assert items[0].card_price_rub is None

    card_data = copy.deepcopy(_load("card_milk.json"))
    card_data["content"]["balanceState"] = "empty"
    card, warnings = parser.parse_card_payload(card_data, requested_id="2059346", tier="cdp")
    assert card.is_available is False
    assert card.price_rub is None
    assert card.old_price_rub is None
    assert card.card_price_rub is None
    assert warnings == []


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices")
def test_conditional_discount_and_loyalty_never_overwrite_price_rub() -> None:
    # Case 1: regular price + separate unitPriceWithConditionalDiscount
    feed_cond = {
        "content": {
            "items": [
                {
                    "masterData": {"plu": "555001", "slug": "tea", "unit": 1, "unitName": "шт", "weight": 100},
                    "title": "Чай с условием",
                    "balanceState": "many",
                    "priceTag": {
                        "price": 19900,
                        "grossPrice": None,
                        "discountMinimumAmount": 2,
                        "unitPriceWithConditionalDiscount": 14900,
                        "discountCondition": "от 2 шт",
                        "potentialPointsForOrangeCard": 500,
                    },
                },
                {
                    "masterData": {"plu": "555002", "slug": "club-only", "unit": 1, "unitName": "шт", "weight": 100},
                    "title": "Кофе только по карте Х5 Клуб",
                    "balanceState": "many",
                    "priceTag": {
                        "price": 24900,
                        "grossPrice": None,
                        "discountMinimumAmount": 0,
                        "unitPriceWithConditionalDiscount": None,
                        "discountCondition": "по карте Х5 Клуб",
                    },
                },
                {
                    "masterData": {
                        "plu": "555003",
                        "slug": "multibuy-with-gross",
                        "unit": 1,
                        "unitName": "шт",
                        "weight": 100,
                    },
                    "title": "Сок от 2 шт с обычной ценой в grossPrice",
                    "balanceState": "many",
                    "priceTag": {
                        "price": 9900,
                        "grossPrice": 13900,
                        "discountMinimumAmount": 2,
                        "unitPriceWithConditionalDiscount": None,
                        "discountCondition": "от 2 шт",
                    },
                },
            ]
        }
    }
    items, _ = parser.parse_search_feed(feed_cond)
    assert items[0].price_rub == 199.0
    assert items[0].card_price_rub == 149.0
    assert items[0].promo_condition == "от 2 шт"

    assert items[1].price_rub is None
    assert items[1].card_price_rub == 249.0
    assert items[1].promo_condition == "по карте Х5 Клуб"

    assert items[2].price_rub == 139.0
    assert items[2].old_price_rub is None
    assert items[2].card_price_rub == 99.0
    assert items[2].promo_condition == "от 2 шт"


def _assert_search_and_card_prices(tag: dict, expected: tuple) -> None:
    product = {"masterData": {"plu": "555001"}, "title": "Чай", "balanceState": "many", "priceTag": tag}
    (row,), _ = parser.parse_search_feed({"content": {"items": [product]}})
    card, _ = parser.parse_card_payload({"content": product}, requested_id="555001", tier="cdp")
    for result in (row, card):
        assert (result.price_rub, result.old_price_rub, result.card_price_rub, result.promo_condition) == expected


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("condition", "ordinary"), [("только с купоном", "без купона"), ("по промокоду", "без промокода")]
)
def test_coupon_and_promo_code_requirements_follow_the_conditional_price(condition: str, ordinary: str) -> None:
    prices = {"price": 14900, "grossPrice": 19900, "discountMinimumAmount": 0}
    for label in (ordinary, "Акция без условий"):
        _assert_search_and_card_prices({**prices, "discountCondition": label}, (149, 199, None, None))

    tag = {**prices, "discountCondition": condition}
    _assert_search_and_card_prices({**tag, "unitPriceWithConditionalDiscount": 12900}, (149, 199, 129, condition))
    _assert_search_and_card_prices(tag, (199, None, 149, condition))
    for gross in (None, True, "invalid"):
        _assert_search_and_card_prices({**tag, "grossPrice": gross}, (None, None, 149, condition))


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("waiver", "restriction"),
    [
        ("Акция без купона и промокода", "Без купона и только по промокоду"),
        ("Без промо-кода или купона", "Без промо-кода, только с купоном"),
        ("Без купонов и промо кодов", "Без купона и промокода, по карте"),
        ("Купон не требуется", "Купон не требуется, но нужен промокод"),
        ("ПРОМОКОД НЕ НУЖЕН", "Х5 Клуб; промокод не нужен"),
        ("Купон и промокод не нужны", "Купон и промокод не нужны при подписке PLUS"),
        ("Не требуется промо-код", "По промокоду; купон не нужен"),
        ("Не нужны купоны и промокоды", "Не нужен купон и промокод обязателен"),
        ("Купон или промокод не требуется", "Нужен купон и промокод не нужен"),
        ("Купона не требуется", "Требуется промокод и купон не требуется"),
    ],
)
def test_only_waived_codes_are_ignored_in_the_alternate_price_layout(waiver: str, restriction: str) -> None:
    tag = {"price": 14900, "grossPrice": 19900, "discountMinimumAmount": 0, "discountCondition": waiver}
    _assert_search_and_card_prices({**tag, "discountCondition": restriction}, (199, None, 149, restriction))
    _assert_search_and_card_prices({**tag, "discountMinimumAmount": 2}, (199, None, 149, f"{waiver}; от 2 шт"))
    _assert_search_and_card_prices({**tag, "unitPriceWithConditionalDiscount": 12900}, (149, 199, 129, waiver))
    _assert_search_and_card_prices(tag, (149, 199, None, None))
    _assert_search_and_card_prices({**tag, "grossPrice": None}, (149, None, None, None))


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("restricted", "ordinary"),
    [
        ("Не нужны купоны и промокод обязателен", "Не нужны купоны и промокод"),
        ("Нужен купон и промокоды не нужны", "Купон и промокоды не нужны"),
        ("Не требуются промо-коды и купон нужен!", "Не требуются промо-коды; купон не нужен!"),
        ("Требуется промо код и купоны не нужны", "Не требуется промо код, и купоны не нужны"),
        ("Не нужны промокоды и купоны обязательны", "Не нужны промокоды и купоны. Обязателен чек."),
        ("Нужны купоны и промокоды не требуются", "Купоны и промокоды не требуются, нужен чек"),
        ("Купон обязателен, а промокоды не нужны", "Купон не обязателен, а промокоды не нужны"),
        ("Не нужны купоны и промокод — обязателен", "Не нужны купоны; промокод — не обязателен"),
    ],
)
def test_each_required_code_survives_a_neighboring_waiver(restricted: str, ordinary: str) -> None:
    prices = {"price": 14900, "grossPrice": 19900, "discountMinimumAmount": 0}
    _assert_search_and_card_prices({**prices, "discountCondition": ordinary}, (149, 199, None, None))
    _assert_search_and_card_prices({**prices, "discountCondition": restricted}, (199, None, 149, restricted))


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize("minimum", [True, 1.5, "2 или 3"])
def test_unreadable_minimum_does_not_make_a_restricted_price_ordinary(minimum: object) -> None:
    terms = {"discountMinimumAmount": minimum, "discountCondition": None}
    label = "минимальное количество не уточнено"
    _assert_search_and_card_prices(
        {**terms, "price": 19900, "unitPriceWithConditionalDiscount": 14900}, (199, None, 149, label)
    )
    _assert_search_and_card_prices({**terms, "price": 14900}, (None, None, 149, label))
    # The unreadable threshold alone cannot distinguish a struck gross price from a regular one.
    alternate = {**terms, "price": 14900, "grossPrice": 19900}
    _assert_search_and_card_prices(alternate, (None, None, 149, label))
    _assert_search_and_card_prices(
        {**alternate, "discountCondition": "только с купоном"}, (199, None, 149, f"только с купоном; {label}")
    )


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize("slot", ["price", "unitPriceWithConditionalDiscount"])
def test_an_unreadable_amount_cannot_switch_the_discount_to_another_price_slot(slot: str) -> None:
    for condition in ("Х5 Клуб", "только с купоном"):
        tag = {"price": 14900, "grossPrice": 19900, "discountCondition": condition}
        _assert_search_and_card_prices({**tag, slot: "invalid"}, (None, None, None, condition))


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize("bad_kopecks", [0.1, 14900.5, "²"])
def test_bad_kopecks_neither_round_into_prices_nor_abort_the_other_quote(bad_kopecks: object) -> None:
    label = "только с купоном"
    tag = {"price": 19900.0, "unitPriceWithConditionalDiscount": "14900", "discountCondition": label}
    _assert_search_and_card_prices(tag, (199, None, 149, label))
    _assert_search_and_card_prices({**tag, "price": bad_kopecks}, (None, None, 149, label))
    _assert_search_and_card_prices({**tag, "unitPriceWithConditionalDiscount": bad_kopecks}, (None, None, None, label))


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-NO-FABRICATION")
def test_an_explicit_no_card_sale_does_not_require_a_card() -> None:
    tag = {"price": 14900, "grossPrice": 19900, "discountCondition": "без карты", "discountMinimumAmount": 0}
    _assert_search_and_card_prices(tag, (149, 199, None, None))


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices")
def test_adversarial_kopeck_overflow_bool_nan_and_non_string_fields_stay_safe() -> None:
    malformed = {
        "content": {
            "items": [
                {
                    "masterData": {"plu": "888001", "slug": "x", "unit": 1, "unitName": ["шт"], "weight": True},
                    "title": ["bad", "title"],
                    "rating": True,
                    "ratingCount": 10**400,
                    "reviewCount": -5,
                    "balanceState": "many",
                    "medianPrice": 12000,
                    "priceTag": {
                        "price": 10**400,
                        "grossPrice": True,
                        "unitPriceWithConditionalDiscount": -100,
                    },
                    "image": {"cropUrlTemplate": "http://evil.com/%s.jpg"},
                },
                {
                    "masterData": {"plu": "888002", "slug": "zero", "unit": 1, "unitName": "шт"},
                    "title": "Нулевая цена",
                    "balanceState": "many",
                    "medianPrice": 15000,
                    "priceTag": {"price": 0, "grossPrice": 0},
                },
            ]
        }
    }
    items, _ = parser.parse_search_feed(malformed)
    assert len(items) == 2
    assert items[0].title == "bad"
    assert "[" not in (items[0].title or "")
    assert items[0].price_rub is None
    assert items[0].old_price_rub is None
    assert items[0].card_price_rub is None
    assert items[0].rating is None
    assert items[0].rating_count is None
    assert items[0].review_count is None
    assert items[0].weight_g is None
    assert items[0].image_url is None
    # medianPrice MUST NOT be promoted into price_rub when priceTag.price is 0!
    assert items[1].price_rub is None
    assert items[1].price_rub != 0


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices")
def test_conditional_only_card_emits_info_note_and_keeps_price_rub_none() -> None:
    club_card = copy.deepcopy(_load("card_milk.json"))
    club_card["content"]["priceTag"] = {
        "price": 19900,
        "grossPrice": None,
        "discountMinimumAmount": 0,
        "unitPriceWithConditionalDiscount": None,
        "discountCondition": "по карте Х5 Клуб",
    }
    card, warnings = parser.parse_card_payload(club_card, requested_id="2059346", tier="cdp")
    assert card.price_rub is None
    assert card.card_price_rub == 199.0
    assert any(w.startswith("info:card_price_only:") for w in warnings)


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.drift-and-selfcheck")
def test_parse_card_rejects_wrong_or_corrupted_upstream_plu() -> None:
    wrong = copy.deepcopy(_load("card_milk.json"))
    wrong["content"]["plu"] = "9999999"
    wrong["content"]["masterData"]["plu"] = "9999999"
    with pytest.raises(ValueError, match="PLU mismatch"):
        parser.parse_card_payload(wrong, requested_id="2059346", tier="cdp")

    corrupted = copy.deepcopy(_load("card_milk.json"))
    corrupted["content"]["plu"] = {"nested": "2059346"}
    with pytest.raises(ValueError, match="PLU mismatch"):
        parser.parse_card_payload(corrupted, requested_id="2059346", tier="cdp")


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.walls")
def test_is_not_found_payload_ignores_non_string_error_code_containers() -> None:
    assert parser.is_not_found_payload({"error": {"code": ["NOT_FOUND"]}}) is False
