"""Offline tests for M.Video pure BFF parsers against real captured fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mvideo_connector import parser

FIXTURES = Path(__file__).resolve().parent / "fixtures"
HOSTS = ("www.mvideo.ru", "mvideo.ru")
SITE = "https://www.mvideo.ru"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# START_BLOCK_URL_AND_ID_TESTS
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("400839571", "400839571"),
        ("  400839571  ", "400839571"),
        ("https://www.mvideo.ru/products/400839571", "400839571"),
        ("https://www.mvideo.ru/products/noutbuk-h-book-14-ipk4-t54e4wo-400839571", "400839571"),
        ("https://mvideo.ru/products/noutbuk-400839571/specification", "400839571"),
        ("/products/noutbuk-400839571", "400839571"),
        ("www.mvideo.ru/products/400839571", "400839571"),
    ],
)
def test_extract_product_id_accepts_valid_inputs(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw, hosts=HOSTS) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "123",  # too short
        "abc400839571",
        "400839571?evil=1",
        "400839571/../other",
        "https://evil.example/products/400839571",
        "https://mvideo.ru.evil.example/products/400839571",
        "https://sub.mvideo.ru/products/400839571",
        "file:///products/400839571",
        "javascript:alert(1)",
        "//www.mvideo.ru/products/400839571",
        "https://www.mvideo.ru/personal/orders/400839571",
    ],
)
@pytest.mark.req("R-MVIDEO-CONNECTOR", "R-MVIDEO-CONNECTOR.hosts")
def test_extract_product_id_rejects_untrusted_or_malformed_inputs(raw: str) -> None:
    assert parser.extract_product_id(raw, hosts=HOSTS) is None


def test_normalize_image_url_enforces_cdn_allowlist() -> None:
    assert (
        parser.normalize_image_url("product-medias/photos/400839571/img.jpg")
        == "https://img.mvideo.ru/product-medias/photos/400839571/img.jpg"
    )
    assert parser.normalize_image_url("https://static.mvideo.ru/a/b.jpg") == "https://static.mvideo.ru/a/b.jpg"
    assert parser.normalize_image_url("https://evil.example/a.jpg") == ""
    assert parser.normalize_image_url("product-medias/../secret") == ""
    assert parser.normalize_image_url(None) == ""


# END_BLOCK_URL_AND_ID_TESTS


# START_BLOCK_FIXTURE_PARSER_TESTS
@pytest.mark.req("R-MVIDEO-CONNECTOR", "R-MVIDEO-CONNECTOR.prices")
def test_real_captured_search_pipeline_matches_ground_truth() -> None:
    """Real captured fixtures: regular price, old price, separate M.Club bonus, seller, stock."""
    search_raw = _load("search_ids.json")
    details_raw = _load("details_list.json")
    prices_raw = _load("prices.json")

    status, pids, total = parser.parse_search_ids(search_raw)
    assert status == "ok"
    assert pids == ["400839571", "402165412", "401169208"]
    assert total == 33062

    prices_map = parser.parse_prices_map(prices_raw)
    items, warnings = parser.parse_search_items(pids, details_raw, prices_map, site_base=SITE, hosts=HOSTS)
    assert warnings == []
    assert len(items) == 3

    # 1. Discounted 1P product: salePrice 69999, basePrice 79999, bonus 3500 (NEVER subtracted!)
    first = items[0]
    assert first.product_id == "400839571"
    assert first.title == "Ноутбук H-book 14 IPK4 (T54E4WО)"
    assert first.brand == "Horizont"
    assert first.seller == ""
    assert first.price_rub == 69999.0
    assert first.old_price_rub == 79999.0
    assert first.discount_percent == 13
    assert first.bonus_rubles == 3500
    assert first.rating == 4.85
    assert first.review_count == 39
    assert first.is_available is True
    assert first.is_showcase is False
    assert first.url == "https://www.mvideo.ru/products/noutbuk-h-book-14-ipk4-t54e4wo-400839571"
    assert first.image_url.startswith("https://img.mvideo.ru/product-medias/photos/400839571/")

    # 2. Non-discounted 1P product: basePrice == salePrice (99990) -> old_price_rub MUST be None
    second = items[1]
    assert second.product_id == "402165412"
    assert second.price_rub == 99990.0
    assert second.old_price_rub is None
    assert second.discount_percent is None
    assert second.bonus_rubles == 5000

    # 3. Discounted 3P marketplace corporate seller
    third = items[2]
    assert third.product_id == "401169208"
    assert third.seller == 'ООО "СОВРЕМЕННЫЕ УСТРОЙСТВА"'
    assert third.price_rub == 117305.0
    assert third.old_price_rub == 143440.0
    assert third.bonus_rubles == 5865


def test_real_captured_card_matches_ground_truth() -> None:
    card_raw = _load("card.json")
    prices_raw = _load("prices.json")
    prices_map = parser.parse_prices_map(prices_raw)

    card, warnings = parser.parse_product_card(
        card_raw, prices_map, requested_id="400839571", site_base=SITE, hosts=HOSTS
    )
    assert card is not None
    assert warnings == []
    assert card.product_id == "400839571"
    assert card.title == "Ноутбук H-book 14 IPK4 (T54E4WО)"
    assert card.brand == "Horizont"
    assert card.category == "Ноутбуки"
    assert card.price_rub == 69999.0
    assert card.old_price_rub == 79999.0
    assert card.bonus_rubles == 3500
    assert card.rating == 4.85
    assert card.review_count == 39
    assert card.is_available is True
    assert card.is_showcase is False
    assert card.used_product_type == ""
    assert card.properties  # key specs extracted from properties.key


# END_BLOCK_FIXTURE_PARSER_TESTS


# START_BLOCK_EDGE_CASES
def test_zero_and_missing_prices_stay_none_and_bonus_never_becomes_price() -> None:
    payload = {
        "success": True,
        "body": {
            "materialPrices": [
                {
                    "productId": "400839571",
                    "price": {"salePrice": 0, "basePrice": 0, "applyPersonalPrice": False},
                    "bonusRubles": {"total": 2500},
                },
                {
                    "productId": "402165412",
                    "price": {"salePrice": None, "basePrice": -100},
                    "bonusRubles": {"total": 1000},
                },
            ]
        },
    }
    pmap = parser.parse_prices_map(payload)
    assert pmap["400839571"]["price_rub"] is None
    assert pmap["400839571"]["old_price_rub"] is None
    assert pmap["400839571"]["bonus_rubles"] == 2500
    assert pmap["402165412"]["price_rub"] is None


def test_parse_search_ids_distinguishes_empty_from_drift() -> None:
    empty = {"success": True, "body": {"total": 0, "products": []}}
    assert parser.parse_search_ids(empty) == ("empty", [], 0)

    # Pagination past total is an honest empty page, not parser drift.
    past_end = {"success": True, "body": {"total": 58, "products": []}}
    assert parser.parse_search_ids(past_end, offset=58) == ("empty", [], 58)
    assert parser.parse_search_ids(past_end, offset=60) == ("empty", [], 58)
    # Within-range empty products with positive total stays drift.
    assert parser.parse_search_ids(past_end, offset=0) == ("drift", [], 58)
    assert parser.parse_search_ids(past_end, offset=12) == ("drift", [], 58)

    drift_false = {"success": False, "body": {"total": 0, "products": []}}
    assert parser.parse_search_ids(drift_false)[0] == "drift"

    drift_missing_products = {"success": True, "body": {"total": 10}}
    assert parser.parse_search_ids(drift_missing_products)[0] == "drift"

    drift_bad_ids = {"success": True, "body": {"total": 10, "products": ["not-an-id"]}}
    assert parser.parse_search_ids(drift_bad_ids)[0] == "drift"
    assert parser.parse_search_ids(drift_bad_ids, offset=20)[0] == "drift"


def test_card_flags_showcase_used_soldout_and_personal_price() -> None:
    card_raw = _load("card.json")
    card_raw["body"]["status"]["soldOut"] = True
    card_raw["body"]["status"]["showCase"] = True
    card_raw["body"]["usedProductType"] = "MARKDOWN"
    card_raw["body"]["rating"] = {"star": 0, "count": 0}
    prices_map = {
        "400839571": {
            "price_rub": 50000.0,
            "old_price_rub": None,
            "discount_percent": None,
            "bonus_rubles": None,
            "personal_price_applied": True,
        }
    }
    card, warnings = parser.parse_product_card(
        card_raw, prices_map, requested_id="400839571", site_base=SITE, hosts=HOSTS
    )
    assert card is not None
    assert card.is_available is False
    assert card.is_showcase is True
    assert card.used_product_type == "MARKDOWN"
    assert card.rating is None
    assert any(w.startswith("showcase_unit:") for w in warnings)
    assert any(w.startswith("used_product:") for w in warnings)
    assert any(w.startswith("personal_price_applied:") for w in warnings)


# END_BLOCK_EDGE_CASES
