"""Offline pure-parser tests for magnit_connector.parser against real captured fixtures."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from magnit_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1000172832", "1000172832"),
        ("8000008410", "8000008410"),
        ("https://magnit.ru/product/1000172832", "1000172832"),
        (
            "https://magnit.ru/product/1000172832-kubanskiy_molochnik_moloko_3_4_6_720g_pl_kan_leningradskiy_6",
            "1000172832",
        ),
        ("https://www.magnit.ru/product/8000008410?shopCode=992301&shopType=1", "8000008410"),
        ("magnit.ru/product/9039215501-yabloki_novyy_urozhay/", "9039215501"),
    ],
)
def test_extract_product_id_valid(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw) == expected


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "0",
        "00000000",
        "123",
        "abc123456",
        "../1000172832",
        "https://evil.example/product/1000172832",
        "https://magnit.ru@evil.example/product/1000172832",
        "https://magnit.ru.evil.example/product/1000172832",
        "https://ozon.ru/product/1000172832/",
        "file:///product/1000172832",
        "ftp://magnit.ru/product/1000172832",
        "https://magnit.ru/profile/orders/1000172832",
        "https://magnit.ru/product/0000000000",
    ],
)
def test_extract_product_id_rejects_invalid_and_off_host(raw: str) -> None:
    assert parser.extract_product_id(raw) is None


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
def test_validate_store_code() -> None:
    assert parser.validate_store_code("992301") == "992301"
    assert parser.validate_store_code(" 992301 ") == "992301"
    for bad in ("", "000000", "992301/../../etc", "abc", "12", "992301?x=1"):
        assert parser.validate_store_code(bad) is None


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.prices")
def test_parse_search_milk_separates_loyalty_card_from_regular_price() -> None:
    parsed = parser.parse_search(load_json("search_milk.json"), store_code="992301")
    assert parsed["total"] == 28
    assert parsed["has_more"] is True
    assert parsed["next_offset"] == 10
    items = parsed["items"]
    assert len(items) == 4

    # Item 0 carries 'По карте' loyalty badge: regular price_rub MUST be None, card_price_rub = 92.99.
    card_item = items[0]
    assert card_item["product_id"] == "1000172832"
    assert card_item["price_rub"] is None
    assert card_item["card_price_rub"] == 92.99
    assert card_item["price_kind"] == "loyalty_card"
    assert card_item["weight_g"] == 720
    assert card_item["unit"] == "шт"
    assert card_item["is_weighted"] is False
    assert card_item["in_stock"] is True
    assert card_item["quantity"] == 17
    assert card_item["rating"] == 4.9
    assert card_item["rating_count"] == 533
    assert card_item["review_count"] == 49
    assert "По карте" in card_item["badges"]
    assert card_item["url"].startswith("https://magnit.ru/product/1000172832")

    # Item 1 has NO 'По карте' badge (only '+5% с Премиум' cashback): everyday price_rub = 169.99.
    reg_item = items[1]
    assert reg_item["product_id"] == "1000169025"
    assert reg_item["price_rub"] == 169.99
    assert reg_item["card_price_rub"] is None
    assert reg_item["price_kind"] == "regular"
    assert reg_item["weight_g"] == 1400
    assert reg_item["in_stock"] is True

    # Item 2: regular 85.99 RUB, 900g.
    assert items[2]["product_id"] == "1000531623"
    assert items[2]["price_rub"] == 85.99
    assert items[2]["card_price_rub"] is None
    assert items[2]["weight_g"] == 900

    # Item 3: 'По карте' 104.99 RUB, 930ml.
    assert items[3]["product_id"] == "8000026014"
    assert items[3]["price_rub"] is None
    assert items[3]["card_price_rub"] == 104.99
    assert items[3]["volume_ml"] == 930


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.weighted", "R-MAGNIT-CONNECTOR.prices")
def test_parse_search_weighted_apples_separates_loyalty_and_regular_unit_prices() -> None:
    parsed = parser.parse_search(load_json("search_apples_weighted.json"), store_code="992301")
    items = parsed["items"]
    assert len(items) == 3

    # Weighted 800g shelf step with 'По карте': 47.99 for 800g, conditional 59.99/1kg MUST stay in card_unit_price_rub!
    w_card = items[1]
    assert w_card["product_id"] == "9039215501"
    assert w_card["is_weighted"] is True
    assert w_card["unit"] == "800г"
    assert w_card["weight_g"] == 800
    assert w_card["price_rub"] is None
    assert w_card["card_price_rub"] == 47.99
    assert w_card["price_kind"] == "loyalty_card"
    assert w_card["unit_price_rub"] is None
    assert w_card["card_unit_price_rub"] == 59.99
    assert w_card["unit_price_label"] == "1кг"

    # Weighted 800g shelf step regular (no 'По карте'): 107.51 for 800g, everyday 134.39 per 1kg.
    w_reg = items[2]
    assert w_reg["product_id"] == "3414400007"
    assert w_reg["is_weighted"] is True
    assert w_reg["unit"] == "800г"
    assert w_reg["weight_g"] == 800
    assert w_reg["price_rub"] == 107.51
    assert w_reg["card_price_rub"] is None
    assert w_reg["price_kind"] == "regular"
    assert w_reg["unit_price_rub"] == 134.39
    assert w_reg["card_unit_price_rub"] is None
    assert w_reg["unit_price_label"] == "1кг"


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-MAGNIT-CONNECTOR")
def test_parse_search_empty_zero_matches() -> None:
    parsed = parser.parse_search(load_json("search_empty.json"), store_code="992301")
    assert parsed["items"] == []
    assert parsed["total"] == 0
    assert parsed["has_more"] is False


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.prices")
def test_zero_missing_and_out_of_stock_prices_and_promos_are_none_never_zero() -> None:
    raw = copy.deepcopy(load_json("search_milk.json"))
    raw["items"][1]["price"] = 0  # regular item with 0 kopecks
    raw["items"][2]["quantity"] = 0  # regular item out of stock with stale promo
    raw["items"][2]["promotion"] = {"isPromotion": True, "oldPrice": 12999, "discountPercent": 34}
    raw["items"][0]["price"] = None  # loyalty item missing price
    parsed = parser.parse_search(raw, store_code="992301")

    assert parsed["items"][1]["price_rub"] is None
    assert parsed["items"][1]["card_price_rub"] is None
    assert parsed["items"][2]["in_stock"] is False
    assert parsed["items"][2]["price_rub"] is None
    assert parsed["items"][2]["card_price_rub"] is None
    assert parsed["items"][2]["old_price_rub"] is None
    assert parsed["items"][2]["discount_percent"] is None
    assert parsed["items"][0]["price_rub"] is None
    assert parsed["items"][0]["card_price_rub"] is None


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.prices", "R-MAGNIT-CONNECTOR.weighted")
def test_parse_card_regular_loyalty_and_weighted() -> None:
    # Regular card (8000008410)
    card_reg, warnings_reg = parser.parse_card(
        load_json("card_coffee_regular.json"), product_id="8000008410", store_code="992301"
    )
    assert warnings_reg == []
    assert card_reg["product_id"] == "8000008410"
    assert card_reg["brand"] == "Monarch"
    assert card_reg["manufacturer"] == "Якобс Дау Эгбертс Рус"
    assert card_reg["price_rub"] == 399.99
    assert card_reg["card_price_rub"] is None
    assert card_reg["price_kind"] == "regular"
    assert card_reg["old_price_rub"] == 759.99
    assert card_reg["discount_percent"] == 47
    assert card_reg["weight_g"] == 200
    assert card_reg["in_stock"] is True
    assert card_reg["composition"] == "Кофе натуральный жареный молотый"

    # Loyalty card with oldPrice (1000488455): MUST NOT promote oldPrice to everyday price_rub!
    card_loy, warnings_loy = parser.parse_card(
        load_json("card_coffee_loyalty.json"), product_id="1000488455", store_code="992301"
    )
    assert card_loy["price_rub"] is None
    assert card_loy["card_price_rub"] == 349.99
    assert card_loy["price_kind"] == "loyalty_card"
    assert card_loy["old_price_rub"] == 399.99
    assert card_loy["discount_percent"] == 12
    assert card_loy["nutrition_per_100g"]["Ккал"] == "50"
    assert any(w.startswith("info:loyalty_card_only") for w in warnings_loy)

    # Weighted loyalty card (9039215501): unit_price_rub MUST be None, card_unit_price_rub = 59.99!
    card_w, _ = parser.parse_card(load_json("card_apple_weighted.json"), product_id="9039215501", store_code="992301")
    assert card_w["is_weighted"] is True
    assert card_w["unit"] == "800г"
    assert card_w["weight_g"] == 800
    assert card_w["price_rub"] is None
    assert card_w["card_price_rub"] == 47.99
    assert card_w["unit_price_rub"] is None
    assert card_w["card_unit_price_rub"] == 59.99
    assert card_w["unit_price_label"] == "1кг"


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.prices")
def test_parse_card_out_of_stock_clears_prices_and_promos() -> None:
    raw = copy.deepcopy(load_json("card_coffee_regular.json"))
    raw["isMissing"] = True
    raw["quantity"] = 0
    card, warnings = parser.parse_card(raw, product_id="8000008410", store_code="992301")
    assert card["in_stock"] is False
    assert card["price_rub"] is None
    assert card["card_price_rub"] is None
    assert card["old_price_rub"] is None
    assert card["discount_percent"] is None
    assert card["unit_price_rub"] is None
    assert card["card_unit_price_rub"] is None
    assert any("info:out_of_stock" in w for w in warnings)


@pytest.mark.req("R-DRIFT")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
def test_parse_card_rejects_mismatched_upstream_id_and_container_repr() -> None:
    raw = load_json("card_coffee_regular.json")
    with pytest.raises(ValueError, match="does not match"):
        parser.parse_card(raw, product_id="9999999999", store_code="992301")

    corrupted = copy.deepcopy(raw)
    corrupted["seoCode"] = {"bad": 1}
    corrupted["storeCode"] = ["bad"]
    card, _ = parser.parse_card(corrupted, product_id="8000008410", store_code="992301")
    assert card["seo_code"] == ""
    assert card["store_code"] == "992301"

    search_raw = copy.deepcopy(load_json("search_milk.json"))
    search_raw["items"][0]["seoCode"] = {"nested": True}
    search_raw["items"][0]["storeCode"] = ["nested"]
    parsed = parser.parse_search(search_raw, store_code="992301")
    assert parsed["items"][0]["seo_code"] == ""
    assert parsed["items"][0]["store_code"] == "992301"


@pytest.mark.req("R-DRIFT")
def test_looks_like_challenge_detects_servicepipe_and_ignores_json() -> None:
    assert parser.looks_like_challenge('<html><script src="https://servicepipe.tech/loaders/abc.js"></script></html>')
    assert parser.looks_like_challenge('<html><meta http-equiv="refresh" content="0; url=/exhkqyad"></html>')
    assert not parser.looks_like_challenge('{"items": [], "pagination": {"totalCount": 0}}')
