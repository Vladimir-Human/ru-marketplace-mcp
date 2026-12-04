"""Pure offline parser and input-validation tests for Auchan (auchan.ru)."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import pytest
from auchan_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# -------------------------------------------------------- slug / URL guard ----


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-AUCHAN-CONNECTOR.isolation")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("moloko-m-ultrapasterizovannoe-3-2-950-g", "moloko-m-ultrapasterizovannoe-3-2-950-g"),
        ("SYR_TOPLENOE_MOLOCHKO_45_RADVKUSA", "syr_toplenoe_molochko_45_radvkusa"),
        (
            "https://www.auchan.ru/product/moloko-m-ultrapasterizovannoe-3-2-950-g/",
            "moloko-m-ultrapasterizovannoe-3-2-950-g",
        ),
        ("https://auchan.ru/product/123456789/?utm_source=test", "123456789"),
        ("www.auchan.ru/product/kp-syr-tofu-klassicheskiy-250g", "kp-syr-tofu-klassicheskiy-250g"),
        ("/product/moloko-123/", "moloko-123"),
    ],
)
def test_extract_slug_accepts_valid_auchan_inputs(raw: str, expected: str) -> None:
    assert parser.extract_slug(raw) == expected


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-AUCHAN-CONNECTOR.isolation")
@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "0",
        "00000",
        "search",
        "v1",
        "https://evil.example/product/moloko-123/",
        "https://www.auchan.ru@evil.example/product/moloko-123/",
        "https://www.auchan.ru.evil.example/product/moloko-123/",
        "http://127.0.0.1:9222/json/version",
        "file:///product/123456789/",
        "ftp://www.auchan.ru/product/123456789/",
        "//evil.example/product/123456789/",
        "https://www.auchan.ru/search/?query=milk",
        "https://www.auchan.ru/product/../../etc/passwd",
        "https://www.auchan.ru/product/moloko\\evil",
        "https://www.auchan.ru./product/moloko-123/",
        "https://www.auchan.ru:8443/product/moloko-123/",
        "http://www.auchan.ru:8080/product/moloko-123/",
        "moloko\r\nX-Injected: 1",
        "молоко-кириллица",
    ],
)
def test_extract_slug_rejects_hostile_and_malformed_inputs(raw: str) -> None:
    assert parser.extract_slug(raw) is None


# ----------------------------------------------------------- search parser ----


@pytest.mark.req("R-NO-FABRICATION", "R-AUCHAN-CONNECTOR", "R-AUCHAN-CONNECTOR.prices")
def test_parse_search_real_fixture_separates_regular_card_deli_and_bulk() -> None:
    parsed = parser.parse_search_payload(load_json("search_milk_live.json"))
    assert parsed["status"] == "ok"
    assert parsed["total"] == 160
    by_code = {item.code: item for item in parsed["items"]}
    assert len(by_code) == 6

    # 1. Regular packaged item
    reg = by_code["moloko-m-ultrapasterizovannoe-3-2-950-g"]
    assert reg.price_rub == 119.99
    assert reg.card_price_rub is None
    assert reg.old_price_rub is None
    assert reg.price_unit == "per_item"
    assert reg.unit == "шт"
    assert reg.volume_ml == 950
    assert reg.weight_g is None
    assert reg.unit_price_rub == round(119.99 * 1000 / 950, 2)
    assert reg.unit_price_basis == "per_l"
    assert reg.in_stock is True
    assert reg.rating == 4.9
    assert reg.review_count == 238
    assert reg.url == "https://www.auchan.ru/product/moloko-m-ultrapasterizovannoe-3-2-950-g/"

    # 2. Loyalty-card item («Карта АШАН», is_pl_discount=True): regular=133.99, card=99.99
    pl = by_code["moloko-mu-u-ultrapasterizovannoe-3-2-925-ml"]
    assert pl.price_rub == 133.99
    assert pl.card_price_rub == 99.99
    assert pl.old_price_rub is None
    assert pl.discount_percent is None
    assert pl.volume_ml == 925

    # 3. Open promo + progressive bulk discount (from 2 pcs -29% kept separate from single-unit price_rub)
    promo = by_code["moloko-ultrapasterizovannoe-mu-u-2-5-925-ml"]
    assert promo.price_rub == 119.99
    assert promo.card_price_rub is None
    assert promo.old_price_rub == 133.99
    assert promo.discount_percent == 10.0
    assert promo.progressive_discount_min_qty == 2
    assert promo.progressive_discount_percent == 29.0

    # 4. Cashback + private label
    tofu = by_code["kp-syr-tofu-klassicheskiy-250g"]
    assert tofu.price_rub == 129.99
    assert tofu.cashback_percent == 5.0
    assert tofu.is_private_label is True
    assert tofu.weight_g == 250
    assert tofu.unit_price_rub == round(129.99 * 1000 / 250, 2)
    assert tofu.unit_price_basis == "per_kg"

    # 5. Weighed per-kg item
    kg = by_code["lakomo-syr-toplen-50-bzmzh-ves"]
    assert kg.price_rub == 749.99
    assert kg.price_unit == "per_kg"
    assert kg.unit == "кг"
    assert kg.unit_price_rub == 749.99
    assert kg.unit_price_basis == "per_kg"
    assert kg.basket_step == 0.25
    assert kg.weight_g is None

    # 6. Weighed per-100g deli item MUST NOT disguise 89.99 as whole-package price_rub
    deli = by_code["syr_toplenoe_molochko_45_radvkusa"]
    assert deli.price_rub is None
    assert deli.card_price_rub is None
    assert deli.price_per_100g_rub == 89.99
    assert deli.unit_price_rub == 899.9
    assert deli.unit_price_basis == "per_kg"
    assert deli.price_unit == "per_100g"
    assert deli.unit == "100г"
    assert deli.basket_step == 0.25


@pytest.mark.req("R-AUCHAN-CONNECTOR")
def test_parse_search_empty_fixture() -> None:
    parsed = parser.parse_search_payload(load_json("search_empty_live.json"))
    assert parsed["status"] == "empty"
    assert parsed["total"] == 0
    assert parsed["items"] == []


@pytest.mark.req("R-NO-FABRICATION", "R-AUCHAN-CONNECTOR.prices")
def test_loyalty_card_without_old_price_never_leaks_into_price_rub() -> None:
    data = copy.deepcopy(load_json("search_milk_live.json"))
    pl_item = next(
        p for p in data["items"][0]["products"] if p["code"] == "moloko-mu-u-ultrapasterizovannoe-3-2-925-ml"
    )
    pl_item["oldPrice"] = None
    parsed = parser.parse_search_payload(data)
    out = next(it for it in parsed["items"] if it.code == "moloko-mu-u-ultrapasterizovannoe-3-2-925-ml")
    assert out.price_rub is None
    assert out.card_price_rub == 99.99


@pytest.mark.req("R-NO-FABRICATION", "R-AUCHAN-CONNECTOR.prices")
def test_per_100g_with_loyalty_discount_separates_regular_and_card() -> None:
    data = copy.deepcopy(load_json("search_milk_live.json"))
    deli = next(p for p in data["items"][0]["products"] if p["code"] == "syr_toplenoe_molochko_45_radvkusa")
    deli["price"] = {"value": 95, "currency": "RUB", "per": "weight_100g"}
    deli["oldPrice"] = {"value": 107, "currency": "RUB", "per": "weight_100g"}
    deli["discount"] = {"is_pl_discount": True, "size": 11}
    parsed = parser.parse_search_payload(data)
    out = next(it for it in parsed["items"] if it.code == "syr_toplenoe_molochko_45_radvkusa")
    assert out.price_rub is None
    assert out.card_price_rub is None
    assert out.price_per_100g_rub == 107.0
    assert out.card_price_per_100g_rub == 95.0
    assert out.unit_price_rub == 1070.0
    assert out.unit_price_basis == "per_kg"


@pytest.mark.req("R-NO-FABRICATION", "R-AUCHAN-CONNECTOR.prices")
@pytest.mark.parametrize("bad_price", [0, -50, False, True, None, "", "0 ₽", float("nan"), float("inf")])
def test_zero_invalid_and_oos_prices_become_none(bad_price: Any) -> None:
    data = copy.deepcopy(load_json("search_milk_live.json"))
    item = data["items"][0]["products"][0]
    item["price"] = {"value": bad_price, "currency": "RUB", "per": "item"}
    parsed = parser.parse_search_payload(data)
    assert parsed["items"][0].price_rub is None

    # Out of stock always zeroes out prices, cashback, and progressive discounts to None
    data2 = copy.deepcopy(load_json("search_milk_live.json"))
    for prod in data2["items"][0]["products"]:
        prod["stock"] = {"qty": 0, "not_available": True}
    parsed2 = parser.parse_search_payload(data2)
    for it in parsed2["items"]:
        assert it.in_stock is False
        assert it.price_rub is None
        assert it.cashback_percent is None
        assert it.progressive_discount_min_qty is None
        assert it.progressive_discount_percent is None


# ------------------------------------------------------------- card parser ----


@pytest.mark.req("R-NO-FABRICATION", "R-AUCHAN-CONNECTOR", "R-AUCHAN-CONNECTOR.prices")
def test_parse_card_real_fixtures() -> None:
    milk = parser.parse_card_payload(load_json("card_milk_live.json"))
    assert milk is not None
    assert milk["code"] == "moloko-m-ultrapasterizovannoe-3-2-950-g"
    assert milk["product_id"] == "5170"
    assert milk["brand"] == "М"
    assert milk["ean"] == "4600949010359"
    assert milk["price_rub"] == 119.99
    assert milk["card_price_rub"] is None
    assert milk["weight_g"] == 950
    assert milk["unit_price_rub"] == round(119.99 * 1000 / 950, 2)
    assert milk["in_stock"] is True
    assert milk["nutrition"] is not None
    assert milk["nutrition"].calories_kcal == 59.0
    assert milk["nutrition"].fats_g == 3.2
    assert len(milk["specs"]) > 10

    pl = parser.parse_card_payload(load_json("card_pl_discount_live.json"))
    assert pl is not None
    assert pl["price_rub"] == 133.99
    assert pl["card_price_rub"] == 99.99
    assert pl["old_price_rub"] is None

    cheese = parser.parse_card_payload(load_json("card_cheese_100g_live.json"))
    assert cheese is not None
    assert cheese["price_rub"] is None
    assert cheese["price_per_100g_rub"] == 89.99
    assert cheese["unit_price_rub"] == 899.9
    assert cheese["price_unit"] == "per_100g"
    assert cheese["weight_g"] is None
    assert cheese["basket_step"] == 0.25


@pytest.mark.req("R-AUCHAN-CONNECTOR")
def test_parse_drift_and_waf_detection() -> None:
    assert parser.parse_search_payload({})["status"] == "drift"
    assert parser.parse_search_payload("not-a-dict")["status"] == "drift"
    assert parser.parse_card_payload({}) is None
    assert parser.looks_like_waf('<script src="/__qrator/qauth.js"></script>') is True
    assert parser.looks_like_waf("Доступ к сайту www.auchan.ru запрещен.") is True
    assert parser.looks_like_waf('{"items": []}') is False
    assert parser.parse_pack_measure("6 x 1 л") == (None, None)
    assert parser.parse_pack_measure("Молоко 1,5 л") == (None, 1500)
    assert parser.parse_pack_measure("Мука 2 кг") == (2000, None)
    assert parser.parse_pack_measure("Сыр 250 гр") == (250, None)
    assert parser.parse_pack_measure("Сливки 200 мл") == (None, 200)
    assert math.isfinite(119.99)

    # Non-RUB currency is refused (never misquoted as RUB)
    foreign = copy.deepcopy(load_json("card_milk_live.json"))
    foreign["price"] = {"value": 10, "currency": "USD", "per": "item"}
    parsed_foreign = parser.parse_card_payload(foreign)
    assert parsed_foreign is not None and parsed_foreign["price_rub"] is None

    # Drifted dict/list values never leak Python container repr()
    drifted = copy.deepcopy(load_json("card_milk_live.json"))
    drifted["gimaId"] = {"bad": 1}
    drifted["mainEan"] = {"nested": "x"}
    drifted["price"] = {"value": 119.99, "currency": "RUB", "per": {"nested": "oops"}}
    drifted["characteristics"] = [{"title": "Тест", "value": {"bad": 1}}, {"title": "Список", "value": ["a", "b"]}]
    parsed_drifted = parser.parse_card_payload(drifted)
    assert parsed_drifted is not None
    assert parsed_drifted["gima_id"] == ""
    assert parsed_drifted["ean"] == ""
    assert parsed_drifted["price_unit"] == ""
    assert parsed_drifted["price_rub"] is None
    assert all("{" not in s.value and "[" not in s.value for s in parsed_drifted["specs"])

    # Wrong-SKU card response mismatches expected_slug and is rejected as drift
    mismatch = parser.parse_card_payload(
        load_json("card_pl_discount_live.json"), expected_slug="totally-different-slug"
    )
    assert mismatch is None
