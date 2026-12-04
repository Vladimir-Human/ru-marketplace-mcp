"""Offline pure parser, host/port validation, SmartCaptcha and grocery price-truth tests for Yandex Lavka."""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any

import pytest
from lavka_connector import parser
from lavka_connector.shape_reference import CARD_REQUIRED_KEYS, SEARCH_REQUIRED_KEYS
from mcp_core import resilience as R

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.req("R-LAVKA-CONNECTOR.hosts-and-identity")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "moloko-25percent-prostokvashino-pasterizovannoe-930-millilitre",
            "moloko-25percent-prostokvashino-pasterizovannoe-930-millilitre",
        ),
        ("c6d535a8d64041f6879dc3c82b4642a8000100010001", "c6d535a8d64041f6879dc3c82b4642a8000100010001"),
        ("https://lavka.yandex.ru/good/moloko-1-liter", "moloko-1-liter"),
        ("https://lavka.yandex.ru:443/good/moloko-1-liter/", "moloko-1-liter"),
        ("http://lavka.yandex.ru:80/213/good/moloko-1-liter", "moloko-1-liter"),
        # Reject off-host, non-standard ports, dots, userinfo, control chars, traversal
        ("https://evil.example/good/moloko-1-liter", None),
        ("https://api.lavka.yandex.ru/good/moloko-1-liter", None),
        ("https://lavka.yandex.ru.evil.com/good/moloko-1-liter", None),
        ("https://lavka.yandex.ru./good/moloko-1-liter", None),
        ("https://.lavka.yandex.ru/good/moloko-1-liter", None),
        ("https://lavka..yandex.ru/good/moloko-1-liter", None),
        ("https://user:pass@lavka.yandex.ru/good/moloko-1-liter", None),
        ("https://lavka.yandex.ru:8443/good/moloko-1-liter", None),
        ("https://lavka.yandex.ru:80/good/moloko-1-liter", None),
        ("http://lavka.yandex.ru:443/good/moloko-1-liter", None),
        ("https://lavka.yandex.ru/good/moloko\r\n1", None),
        ("https://lavka.yandex.ru/good/moloko-1-liter\n", None),
        ("\thttps://lavka.yandex.ru/good/moloko-1-liter", None),
        ("moloko-1-liter\r", None),
        ("https://lavka.yandex.ru/good/moloko%00", None),
        ("https://lavka.yandex.ru/good/../admin", None),
        ("https://lavka.yandex.ru/good/%2e%2e/admin", None),
        ("javascript:alert(1)", None),
        ("", None),
    ],
)
def test_lavka_host_port_and_identifier_validation(raw: str, expected: str | None) -> None:
    assert parser.extract_product_identifier(raw) == expected


@pytest.mark.req("R-LAVKA-CONNECTOR.prices")
def test_lavka_search_fixture_separates_beginner_promo_and_regular_prices() -> None:
    payload = _load("search_milk.json")
    items, warnings, is_empty = parser.parse_search_response(payload, limit=20)
    assert is_empty is False
    assert len(items) == 3
    assert R.health_warnings(warnings) == []
    assert R.shape_drift_warning(payload, SEARCH_REQUIRED_KEYS, source="lavka_search") is None

    # Item 0: unconditional supplier discount (105 RUB, old 109 RUB, 930 ml -> 112.9 RUB/l)
    it0 = items[0]
    assert it0.slug == "moloko-25percent-prostokvashino-pasterizovannoe-930-millilitre"
    assert "\xad" not in (it0.title or "")
    assert it0.price_rub == 105.0
    assert it0.old_price_rub == 109.0
    assert it0.discount_percent == 4
    assert it0.first_order_price_rub is None
    assert it0.plus_price_rub is None
    assert it0.pack_amount == 930.0
    assert it0.pack_unit == "ml"
    assert it0.unit_price_rub == 112.9
    assert it0.unit_price_unit == "₽/л"

    # Item 1: conditional discount_for_beginners (-50% first-order 49 RUB vs everyday 99 RUB)
    it1 = items[1]
    assert it1.price_rub == 99.0
    assert it1.old_price_rub is None
    assert it1.discount_percent is None
    assert it1.first_order_price_rub == 49.0
    assert it1.unit_price_rub == 106.45
    assert it1.unit_price_unit == "₽/л"

    # Item 2: 950 g pack with beginner promo 72 vs everyday 145
    it2 = items[2]
    assert it2.price_rub == 145.0
    assert it2.first_order_price_rub == 72.0
    assert it2.pack_amount == 950.0
    assert it2.pack_unit == "g"
    assert it2.unit_price_rub == 152.63
    assert it2.unit_price_unit == "₽/кг"


@pytest.mark.req("R-LAVKA-CONNECTOR.prices")
def test_lavka_oos_zero_plus_cashback_and_conditional_only_truth() -> None:
    payload = _load("search_milk.json")
    base = copy.deepcopy(payload["cacheProducts"][0])

    # OOS item clears all prices, old_price, discount_percent and unit_price
    oos_item = copy.deepcopy(base)
    oos_item["id"] = "a" * 32
    oos_item["available"] = False
    oos_item["currentPrice"] = 105
    oos_item["oldPrice"] = 109
    oos_prices = parser.extract_prices(oos_item)
    assert oos_prices.is_available is False
    assert oos_prices.price_rub is None
    assert oos_prices.old_price_rub is None
    assert oos_prices.discount_percent is None
    assert oos_prices.first_order_price_rub is None
    assert oos_prices.plus_price_rub is None

    # Zero price -> None (never 0)
    zero_item = copy.deepcopy(base)
    zero_item["currentPrice"] = 0
    zero_item["oldPrice"] = None
    zero_item["discountPricing"] = None
    assert parser.extract_prices(zero_item).price_rub is None

    # Plus/Pay conditional promo with no everyday oldPrice -> price_rub=None, plus_price_rub=89, cashback separate
    plus_item = copy.deepcopy(base)
    plus_item["id"] = "b" * 32
    plus_item["currentPrice"] = 89
    plus_item["oldPrice"] = None
    plus_item["cashback"] = {"amount": 15}
    plus_item["discountPricing"] = {
        "discountCategory": "yandex_plus",
        "promoLabels": {"items": [{"longLabel": "С Я.Пэй и Плюсом"}]},
        "price": "89",
    }
    plus_prices = parser.extract_prices(plus_item)
    assert plus_prices.price_rub is None
    assert plus_prices.plus_price_rub == 89.0
    assert plus_prices.plus_cashback_points == 15.0
    assert plus_prices.conditional_only is True

    # All-OOS search stays healthy=True with info:all_out_of_stock
    all_oos_payload = {
        "layoutItems": [{"type": "good", "id": oos_item["id"]}],
        "cacheProducts": [oos_item],
    }
    items, warnings, is_empty = parser.parse_search_response(all_oos_payload)
    assert not is_empty and len(items) == 1
    assert any(w.startswith("info:all_out_of_stock:") for w in warnings)
    assert R.health_warnings(warnings) == []

    # Conditional-only search stays healthy=True with info:conditional_price_only
    cond_payload = {
        "layoutItems": [{"type": "good", "id": plus_item["id"]}],
        "cacheProducts": [plus_item],
    }
    items_c, warnings_c, _ = parser.parse_search_response(cond_payload)
    assert len(items_c) == 1 and items_c[0].price_rub is None and items_c[0].plus_price_rub == 89.0
    assert any(w.startswith("info:conditional_price_only:") for w in warnings_c)
    assert R.health_warnings(warnings_c) == []


@pytest.mark.req("R-LAVKA-CONNECTOR.hosts-and-identity")
def test_lavka_card_fixtures_and_strict_id_verification() -> None:
    milk = _load("card_milk.json")
    assert R.shape_drift_warning(milk, CARD_REQUIRED_KEYS, source="lavka_card") is None
    card, warnings = parser.parse_card_response(
        milk,
        requested_id="moloko-25percent-prostokvashino-pasterizovannoe-930-millilitre",
        tier="http_json",
    )
    assert R.health_warnings(warnings) == []
    assert card.title == "Молоко 2,5% «Простоквашино» пастеризованное"
    assert card.brand == "Простоквашино"
    assert card.price_rub == 105.0
    assert card.old_price_rub == 109.0
    assert card.calories_per_100g == 53.0
    assert card.protein_per_100g == 3.0
    assert card.fat_per_100g == 2.5
    assert card.carbs_per_100g == 4.7
    assert card.ingredients == "Молоко нормализованное."
    assert card.allergens == ["lactose", "milk"]

    # Beginner promo card preserves everyday 99 RUB and separates 49 RUB first-order promo
    beg = _load("card_beginner_promo.json")
    beg_card, beg_warn = parser.parse_card_response(
        beg,
        requested_id="moloko-25percent-domik-v-derevne-pasterizovannoe-930-millilitre",
        tier="http_json",
    )
    assert R.health_warnings(beg_warn) == []
    assert beg_card.price_rub == 99.0
    assert beg_card.first_order_price_rub == 49.0
    assert beg_card.old_price_rub is None

    # Mismatched ID/slug MUST raise ValueError
    with pytest.raises(ValueError, match="identity mismatch"):
        parser.parse_card_response(milk, requested_id="completely-different-slug", tier="http_json")


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck")
def test_lavka_smartcaptcha_and_csrf_detection() -> None:
    assert parser.detect_smartcaptcha(403, {"x-yandex-captcha": "captcha"}, "") is not None
    assert parser.detect_smartcaptcha(200, {}, "<html><title>Вы не робот?</title></html>") is not None
    assert parser.detect_smartcaptcha(200, {}, "", url="https://lavka.yandex.ru/showcaptcha?retpath=x") is not None
    assert parser.detect_smartcaptcha(200, {}, '{"layoutItems": []}') is None

    html = '<script id="__page_props__-data">{"authProxyCsrfToken": "ap-tok", "csrfToken": "bff-tok"}</script>'
    assert parser.extract_csrf_tokens(html) == ("ap-tok", "bff-tok")


@pytest.mark.req("R-LAVKA-CONNECTOR.hosts-and-identity")
def test_lavka_invisible_and_control_chars_rejected_in_urls_and_images() -> None:
    assert parser.extract_product_identifier("moloko-25\u200b") is None
    assert parser.validate_lavka_url("https://lavka.yandex.ru/good/moloko\u202e") is None
    assert parser.sanitize_image_url("https://avatars.mds.yandex.net/get-grocery-goods/a/b\n") is None
    assert parser.sanitize_image_url("https://avatars.mds.yandex.net/get-grocery-goods/a/b\u200b") is None
    assert (
        parser.sanitize_image_url("https://avatars.mds.yandex.net/get-grocery-goods/a/{w}x{h}")
        == "https://avatars.mds.yandex.net/get-grocery-goods/a/500x500"
    )
    assert parser.extract_product_identifier("moloko-25\ufe0f") is None
    assert parser.validate_lavka_url("https://lavka.yandex.ru/good/moloko\u2060") is None


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck")
def test_lavka_csrf_unclosed_script_tags_no_redos() -> None:
    payload_a = '<script id="__page_props__-data">' * 2500
    t0 = time.perf_counter()
    assert parser.extract_csrf_tokens(payload_a) == ("", "")
    elapsed_a = time.perf_counter() - t0
    assert elapsed_a < 0.05, f"ReDoS regression on unclosed __page_props__ tags: {elapsed_a:.3f}s"

    payload_b = "<script " * 5000
    t1 = time.perf_counter()
    assert parser.extract_csrf_tokens(payload_b) == ("", "")
    elapsed_b = time.perf_counter() - t1
    assert elapsed_b < 0.05, f"ReDoS regression on unclosed script tags: {elapsed_b:.3f}s"


@pytest.mark.req("R-LAVKA-CONNECTOR.prices")
def test_lavka_cashback_only_plus_sticker_preserves_everyday_price_and_rejects_bogus_old_price() -> None:
    # Cashback-only Plus sticker MUST NOT erase everyday price_rub
    cashback_item = {
        "available": True,
        "currentPrice": "149",
        "oldPrice": None,
        "discountPricing": {"cashback": 15},
        "stickersV2": [{"stickerId": "yandex_plus_cashback", "text": "Кэшбэк 15 баллов с Плюсом"}],
    }
    res = parser.extract_prices(cashback_item)
    assert res.price_rub == 149.0
    assert res.plus_price_rub is None
    assert res.plus_cashback_points == 15.0
    assert res.conditional_only is False

    # Bogus oldPrice < currentPrice under discount_for_beginners MUST NOT become everyday price_rub
    bogus_beg = {
        "available": True,
        "currentPrice": "100",
        "oldPrice": "50",
        "discountPricing": {"discountCategory": "discount_for_beginners"},
    }
    res_b = parser.extract_prices(bogus_beg)
    assert res_b.price_rub is None
    assert res_b.first_order_price_rub == 100.0
    assert res_b.conditional_only is True


@pytest.mark.req("R-LAVKA-CONNECTOR.prices")
def test_lavka_mixed_oos_plus_conditional_healthy_and_titleless_oos_warns() -> None:
    mixed_payload = {
        "layoutItems": [{"type": "good", "id": "id1"}, {"type": "good", "id": "id2"}],
        "cacheProducts": [
            {"type": "good", "id": "id1", "deepLink": "oos-item", "title": "Товар 1", "available": False},
            {
                "type": "good",
                "id": "id2",
                "deepLink": "cond-item",
                "title": "Товар 2",
                "available": True,
                "currentPrice": "60",
                "oldPrice": None,
                "discountPricing": {"discountCategory": "discount_for_beginners"},
            },
        ],
    }
    items, warnings, is_empty = parser.parse_search_response(mixed_payload)
    assert is_empty is False and len(items) == 2
    assert R.health_warnings(warnings) == []
    assert any(w.startswith("info:conditional_price_only:") for w in warnings)

    titleless_oos_payload = {
        "layoutItems": [{"type": "good", "id": "id1"}, {"type": "good", "id": "id2"}],
        "cacheProducts": [
            {"type": "good", "id": "id1", "deepLink": "oos-item", "title": "", "available": False},
            {
                "type": "good",
                "id": "id2",
                "deepLink": "ok-item",
                "title": "Молоко",
                "available": True,
                "currentPrice": "105",
            },
        ],
    }
    _, warnings_t, _ = parser.parse_search_response(titleless_oos_payload)
    assert any(w.startswith("title_missing:") for w in warnings_t)


@pytest.mark.req("R-LAVKA-CONNECTOR.hosts-and-identity")
def test_lavka_container_ids_do_not_leak_repr() -> None:
    item, _ = parser._to_search_item(
        {
            "type": "good",
            "id": {"nested": 1},
            "deepLink": ["bad"],
            "title": "Молоко",
            "available": True,
            "currentPrice": "100",
        }
    )
    assert item.product_id is None
    assert item.slug is None
