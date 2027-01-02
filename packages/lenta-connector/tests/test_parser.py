"""Offline pure-parser tests for lenta_connector.parser against real captured fixtures."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from lenta_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.req("R-LENTA-CONNECTOR", "R-LENTA-CONNECTOR.privacy-and-isolation")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("359472", "359472"),
        ("111129", "111129"),
        ("https://lenta.com/product/moloko-past-pitevoe-32-4-bez-zmzh-rossiya-2000ml-359472/", "359472"),
        ("https://www.lenta.com/product/yabloki-grenni-smit-111129/", "111129"),
        ("https://lenta.com/product/359472", "359472"),
        ("lenta.com/product/moloko-359472/", "359472"),
    ],
)
def test_extract_product_id_valid(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw) == expected


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.req("R-LENTA-CONNECTOR", "R-LENTA-CONNECTOR.privacy-and-isolation")
@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "0",
        "000000",
        "abc",
        "../359472",
        "https://evil.example/product/moloko-359472/",
        "https://lenta.com@evil.example/product/moloko-359472/",
        "https://lenta.com.evil.example/product/moloko-359472/",
        "https://magnit.ru/product/359472",
        "file:///product/moloko-359472/",
        "https://lenta.com/profile/orders/359472/",
        "https://lenta.com/product/moloko-000000/",
    ],
)
def test_extract_product_id_rejects_invalid_and_off_host(raw: str) -> None:
    assert parser.extract_product_id(raw) is None


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-LENTA-CONNECTOR", "R-LENTA-CONNECTOR.prices")
def test_parse_search_milk_separates_regular_from_karta_nomer_1() -> None:
    parsed = parser.parse_search(load_json("search_milk.json"))
    assert parsed["total"] == 57
    items = parsed["items"]
    assert len(items) == 3

    # Item 0: regular priceRegular=284.29 MUST be price_rub; Карта №1 price=229.99 MUST stay in card_price_rub!
    it0 = items[0]
    assert it0["product_id"] == "359472"
    assert it0["price_rub"] == 284.29
    assert it0["card_price_rub"] == 229.99
    assert it0["wholesale_price_rub"] is None
    assert it0["volume_ml"] == 2000
    assert it0["unit"] == "шт"
    assert it0["is_weighted"] is False
    assert it0["in_stock"] is True
    assert it0["quantity"] == 17
    assert it0["rating"] == 4.7
    assert it0["rating_count"] == 614
    assert it0["url"] == "https://lenta.com/product/moloko-past-pitevoe-32-4-bez-zmzh-rossiya-2000ml-359472/"

    # Item 1: isBlockedForSale=true -> in_stock=False, prices AND stale discount_percent/old_price_rub MUST be None!
    it1 = items[1]
    assert it1["product_id"] == "571963"
    assert it1["in_stock"] is False
    assert it1["price_rub"] is None
    assert it1["card_price_rub"] is None
    assert it1["old_price_rub"] is None
    assert it1["discount_percent"] is None

    # Item 2: available, regular=131.59, card=104.99, 925ml.
    it2 = items[2]
    assert it2["product_id"] == "670238"
    assert it2["price_rub"] == 131.59
    assert it2["card_price_rub"] == 104.99
    assert it2["volume_ml"] == 925


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-LENTA-CONNECTOR", "R-LENTA-CONNECTOR.weighted", "R-LENTA-CONNECTOR.prices")
def test_parse_search_weighted_apples_preserves_quantum_and_per_kg_prices() -> None:
    parsed = parser.parse_search(load_json("search_apples_weighted.json"))
    items = parsed["items"]
    assert len(items) == 3

    # Weighted 0.7 kg quantum: regular 110.52 (157.89/kg), Карта №1 90.99 (129.99/kg).
    w0 = items[0]
    assert w0["product_id"] == "111129"
    assert w0["is_weighted"] is True
    assert w0["unit"] == "0.7 кг"
    assert w0["weight_g"] == 700
    assert w0["price_rub"] == 110.52
    assert w0["card_price_rub"] == 90.99
    assert w0["unit_price_rub"] == 157.89
    assert w0["card_unit_price_rub"] == 129.99
    assert w0["unit_price_label"] == "1 кг"

    # Piece pack 4шт: regular 178.99, Карта №1 129.99.
    p1 = items[1]
    assert p1["product_id"] == "411013"
    assert p1["is_weighted"] is False
    assert p1["unit"] == "шт"
    assert p1["price_rub"] == 178.99
    assert p1["card_price_rub"] == 129.99

    # Weighted 1.2 kg quantum: regular 176.87 (147.39/kg), Карта №1 143.99 (119.99/kg).
    w2 = items[2]
    assert w2["product_id"] == "689273"
    assert w2["is_weighted"] is True
    assert w2["unit"] == "1.2 кг"
    assert w2["weight_g"] == 1200
    assert w2["price_rub"] == 176.87
    assert w2["card_price_rub"] == 143.99
    assert w2["unit_price_rub"] == 147.39
    assert w2["card_unit_price_rub"] == 119.99


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-LENTA-CONNECTOR", "R-LENTA-CONNECTOR.prices")
def test_wholesale_bulk_tier_and_zero_prices_stay_separate() -> None:
    raw = copy.deepcopy(load_json("search_milk.json"))
    raw["items"][0]["quantityDiscount"] = [{"quantity": 3, "price": 19999}]
    raw["items"][2]["prices"]["priceRegular"] = 0
    raw["items"][2]["prices"]["price"] = 0
    parsed = parser.parse_search(raw)

    # Wholesale bulk tier never replaces single-unit everyday price_rub!
    assert parsed["items"][0]["price_rub"] == 284.29
    assert parsed["items"][0]["card_price_rub"] == 229.99
    assert parsed["items"][0]["wholesale_price_rub"] == 199.99
    assert parsed["items"][0]["wholesale_min_qty"] == 3

    # Zero kopecks -> None, NEVER 0!
    assert parsed["items"][2]["price_rub"] is None
    assert parsed["items"][2]["card_price_rub"] is None


@pytest.mark.req("R-NO-FABRICATION", "R-LENTA-CONNECTOR.prices")
@pytest.mark.parametrize(
    ("tiers", "field", "whole"),
    [
        ("quantityDiscount", "quantity", 2),
        ("quantityDiscountPromo", "minQuantity", 2.0),
        ("quantityDiscount", "fromQuantity", "2"),
    ],
)
def test_piece_discount_requires_an_exact_minimum(tiers: str, field: str, whole: int | float | str) -> None:
    raw = load_json("search_milk.json")["items"][0]
    raw["features"]["isPersonalPrice"] = False
    raw["prices"].update(price=10_000, priceRegular=10_000, isLoyaltyCardPrice=False, isSubscriptionPrice=False)

    for minimum, expected in ((whole, (2, 70.0, "quantity")), (2.5, (None, None, "unknown"))):
        raw[tiers] = [{field: minimum, "price": 7_000}]
        listing = parser.parse_search({"items": [raw]})["items"][0]
        card, _ = parser.parse_card(raw, product_id="359472")
        for row in (listing, card):
            assert row["is_weighted"] is False and row["price_rub"] == 100
            assert (row["wholesale_min_qty"], row["wholesale_price_rub"], row["promotion_scope"]) == expected


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-LENTA-CONNECTOR")
def test_parse_search_empty_returns_zero_items() -> None:
    parsed = parser.parse_search(load_json("search_empty.json"))
    assert parsed["items"] == []
    assert parsed["total"] == 0


@pytest.mark.req("R-NO-PERSONAL-DATA")
@pytest.mark.req("R-LENTA-CONNECTOR", "R-LENTA-CONNECTOR.privacy-and-isolation", "R-LENTA-CONNECTOR.prices")
def test_parse_card_milk_extracts_details_and_omits_reviewer_pii() -> None:
    raw = copy.deepcopy(load_json("card_milk.json"))
    # Plant a reviewer name to prove parser never leaks reviewer PII.
    raw["reviews"][0]["userName"] = "Иван Петров"
    card, warnings = parser.parse_card(raw, product_id="359472")
    assert warnings == []
    assert card["product_id"] == "359472"
    assert card["brand"] == "ПРАВИЛЬНОЕ МОЛОКО"
    assert card["manufacturer"] == "ООО «Мясо-Молоко Ресурс»"
    assert card["country"] == "Россия"
    assert card["composition"] == "Цельное молоко."
    assert card["price_rub"] == 284.29
    assert card["card_price_rub"] == 229.99
    assert card["volume_ml"] == 2000
    assert card["nutrition_per_100g"]["calories"] == 67.0
    assert card["review_count"] == 2
    assert "Иван Петров" not in json.dumps(card, ensure_ascii=False)

    # OOS card clears prices AND stale discount_percent/old_price_rub.
    oos = copy.deepcopy(raw)
    oos["count"] = 0
    card_oos, w_oos = parser.parse_card(oos, product_id="359472")
    assert card_oos["in_stock"] is False
    assert card_oos["price_rub"] is None
    assert card_oos["card_price_rub"] is None
    assert card_oos["old_price_rub"] is None
    assert card_oos["discount_percent"] is None
    assert any("info:out_of_stock" in w for w in w_oos)


@pytest.mark.req("R-DRIFT")
@pytest.mark.req("R-LENTA-CONNECTOR", "R-LENTA-CONNECTOR.privacy-and-isolation")
def test_parse_card_rejects_mismatched_upstream_id_and_container_repr() -> None:
    raw = load_json("card_milk.json")
    with pytest.raises(ValueError, match="does not match"):
        parser.parse_card(raw, product_id="999999")

    corrupted = copy.deepcopy(raw)
    corrupted["slug"] = {"bad": 1}
    card, _ = parser.parse_card(corrupted, product_id="359472")
    assert card["slug"] == ""

    search_raw = copy.deepcopy(load_json("search_milk.json"))
    search_raw["items"][0]["slug"] = ["bad"]
    parsed = parser.parse_search(search_raw)
    assert parsed["items"][0]["slug"] == ""
