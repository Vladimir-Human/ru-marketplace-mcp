"""Pure offline parser and input-validation tests for Metro Russia (online.metro-cc.ru)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from metro_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ----------------------------------------------------- article / URL guard ----


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-METRO-CONNECTOR.isolation")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("116033", ("article", "116033")),
        ("123456789012", ("article", "123456789012")),
        ("3-2-prof-line-ekoniva-bzmzh-1l", ("slug", "3-2-prof-line-ekoniva-bzmzh-1l")),
        (
            "https://online.metro-cc.ru/products/3-2-prof-line-ekoniva-bzmzh-1l",
            ("slug", "3-2-prof-line-ekoniva-bzmzh-1l"),
        ),
        (
            "https://www.metro-cc.ru/products/400g-syr-maasdam-45-excelsior-bzmzh/?utm=1",
            ("slug", "400g-syr-maasdam-45-excelsior-bzmzh"),
        ),
        (
            "metro-cc.ru/products/ekoniva-ultrapasterizovannoe-32-1l-bzmzh/",
            ("slug", "ekoniva-ultrapasterizovannoe-32-1l-bzmzh"),
        ),
        ("/products/ekoniva-ultrapasterizovannoe-32-1l-bzmzh", ("slug", "ekoniva-ultrapasterizovannoe-32-1l-bzmzh")),
    ],
)
def test_extract_item_accepts_valid_metro_inputs(raw: str, expected: tuple[str, str]) -> None:
    assert parser.extract_item(raw) == expected


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-METRO-CONNECTOR.isolation")
@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "0",
        "00000",
        "search",
        "graphql",
        "https://supergraph.metro-cc.ru/products/3-2-prof-line-ekoniva-bzmzh-1l",
        "https://supergraph.metro-cc.ru/slug_1234567890",
        "https://api.metro-cc.ru/products/116033",
        "https://evil.example/products/3-2-prof-line-ekoniva-bzmzh-1l",
        "https://online.metro-cc.ru@evil.example/products/3-2-prof-line-ekoniva-bzmzh-1l",
        "https://online.metro-cc.ru.evil.example/products/3-2-prof-line-ekoniva-bzmzh-1l",
        "http://127.0.0.1:9222/json/version",
        "file:///products/123456789/",
        "ftp://online.metro-cc.ru/products/123456789/",
        "//evil.example/products/123456789/",
        "https://online.metro-cc.ru/search?q=milk",
        "https://online.metro-cc.ru/products/../../etc/passwd",
        "slug\\evil",
        "https://online.metro-cc.ru./products/3-2-prof-line-ekoniva-bzmzh-1l",
        "https://online.metro-cc.ru:8443/products/3-2-prof-line-ekoniva-bzmzh-1l",
        "http://online.metro-cc.ru:8080/products/3-2-prof-line-ekoniva-bzmzh-1l",
        "116033\r\nX-Injected: 1",
        "молоко-кириллица",
    ],
)
def test_extract_item_rejects_fetch_only_off_host_and_malformed_inputs(raw: str) -> None:
    assert parser.extract_item(raw) is None


# ----------------------------------------------------------- search parser ----


@pytest.mark.req("R-METRO-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "label",
    [
        "125 г × 2",
        "125г х 2 шт",
        "2 пачки по 0,125 кг",
        "2 уп. по 125 г",
        "250 мл x 4",
        "125 г × 2 / 50 г × 5",
        "125 г × 2 / 300 г",
        "2 пачки по 125 г + 50 г",
        "2 пачки по 125 г, подарок 50 г",
        "2 пачки по 125 г, 10 мл",
    ],
)
def test_multipack_component_is_not_a_pack_measure(label: str) -> None:
    assert parser.parse_pack_measure(label) == (None, None)
    raw = {
        "name": label,
        "packing": {"type": "шт"},
        "stocks": [{"store_id": 10, "value": 3, "prices": {"price": 80}}],
    }
    parsed = parser.parse_search_payload({"data": {"search": {"products": {"products": [raw]}}}})
    (item,) = parsed["items"]
    assert item.in_stock is True and item.price_rub == 80
    assert item.unit_price_rub is None and not item.unit_price_basis


@pytest.mark.req("R-METRO-CONNECTOR.prices", "R-NO-FABRICATION")
def test_multipack_preserves_separately_stated_totals_and_plain_measures() -> None:
    assert parser.parse_pack_measure("Кофе 250 г (2 пачки по 125 г)") == (250, None)
    assert parser.parse_pack_measure("Кофе 125 г × 2, всего 250 г") == (250, None)
    assert parser.parse_pack_measure("Кофе 0,125 кг") == (125, None)
    assert parser.parse_pack_measure("Сок 250 мл") == (None, 250)


@pytest.mark.req("R-NO-FABRICATION", "R-METRO-CONNECTOR", "R-METRO-CONNECTOR.prices")
def test_parse_search_milk_separates_single_unit_from_wholesale_and_offline() -> None:
    parsed = parser.parse_search_payload(load_json("search_milk_live.json"))
    assert parsed["status"] == "ok"
    assert parsed["total"] == 32
    items = parsed["items"]
    assert len(items) == 4

    # Item 0: single-unit promo without wholesale tiers, lower offline TC price kept separate
    first = items[0]
    assert first.article == "663925"
    assert first.price_rub == 119.0
    assert first.old_price_rub == 129.0
    assert first.discount_percent == 8.0
    assert first.offline_price_rub == 102.0
    assert first.offline_price_unit == "per_item"
    assert first.wholesale_tiers == []
    assert first.wholesale_price_rub is None
    assert first.volume_ml == 1000
    assert first.unit_price_rub == 119.0
    assert first.unit_price_basis == "per_l"
    assert first.url == "https://online.metro-cc.ru/products/ekoniva-ultrapasterizovannoe-32-1l-bzmzh"

    # Item 1: multi-tier wholesale (от 3 шт -> 109, от 12 шт -> 102) NEVER replaces single-unit 119
    second = items[1]
    assert second.article == "116033"
    assert second.price_rub == 119.0
    assert second.offline_price_rub == 114.0
    assert len(second.wholesale_tiers) == 2
    assert [(t.min_qty, t.price_rub, t.channel) for t in second.wholesale_tiers] == [
        (3.0, 109.0, "in_store"),
        (12.0, 102.0, "in_store"),
    ]
    assert second.wholesale_price_rub == 102.0
    assert second.wholesale_min_qty == 12.0
    assert second.wholesale_channel == "in_store"


@pytest.mark.req("R-NO-FABRICATION", "R-METRO-CONNECTOR", "R-METRO-CONNECTOR.prices")
def test_parse_search_online_levels_and_in_store_levels_both_preserved() -> None:
    parsed = parser.parse_search_payload(load_json("search_online_levels_live.json"))
    assert parsed["status"] == "ok"
    first = parsed["items"][0]
    assert first.article == "469749"
    assert first.price_rub == 242.0
    assert first.offline_price_rub == 219.0
    assert [(t.channel, t.min_qty, t.price_rub, t.discount_percent) for t in first.wholesale_tiers] == [
        ("online", 3.0, 218.0, 10.0),
        ("in_store", 3.0, 199.0, None),
        ("in_store", 15.0, 174.0, None),
    ]
    # Online tier preferred for wholesale summary while all in-store tiers stay in wholesale_tiers
    assert first.wholesale_price_rub == 218.0
    assert first.wholesale_min_qty == 3.0
    assert first.wholesale_channel == "online"


@pytest.mark.req("R-NO-FABRICATION", "R-METRO-CONNECTOR", "R-METRO-CONNECTOR.prices")
def test_parse_search_weighed_cheese_separates_pack_price_from_per_kg_unit_and_tiers() -> None:
    parsed = parser.parse_search_payload(load_json("search_cheese_weight_live.json"))
    assert parsed["status"] == "ok"
    cheese = parsed["items"][0]
    assert cheese.article == "82834"
    assert cheese.price_rub == 507.6
    assert cheese.old_price_rub == 575.6
    assert cheese.price_unit == "per_pack"
    assert cheese.unit == "кг"
    assert cheese.pack_size == 0.4
    assert cheese.weight_g == 400
    assert cheese.unit_price_rub == 1269.0
    assert cheese.unit_price_basis == "per_kg"
    assert cheese.offline_price_rub == 1329.0
    assert cheese.offline_price_unit == "per_kg"
    assert cheese.wholesale_price_rub == 1199.0
    assert cheese.wholesale_min_qty == 1.1
    assert cheese.wholesale_price_unit == "per_kg"


@pytest.mark.req("R-METRO-CONNECTOR")
def test_parse_search_empty_fixture() -> None:
    parsed = parser.parse_search_payload(load_json("search_empty_live.json"))
    assert parsed["status"] == "empty"
    assert parsed["total"] == 0
    assert parsed["items"] == []


@pytest.mark.req("R-NO-FABRICATION", "R-METRO-CONNECTOR.prices")
@pytest.mark.parametrize("bad_price", [0, -10, False, True, None, "", float("nan"), float("inf")])
def test_missing_zero_or_oos_price_never_falls_back_to_wholesale_or_offline(bad_price: Any) -> None:
    data = copy.deepcopy(load_json("search_milk_live.json"))
    prod = data["data"]["search"]["products"]["products"][1]
    prod["stocks"][0]["prices"]["price"] = bad_price
    parsed = parser.parse_search_payload(data)
    item = parsed["items"][1]
    assert item.price_rub is None
    assert item.wholesale_price_rub == 102.0  # wholesale tier still separate, never promoted!

    data2 = copy.deepcopy(load_json("search_milk_live.json"))
    data2["data"]["search"]["products"]["products"][1]["stocks"][0]["eshop_availability"] = False
    parsed2 = parser.parse_search_payload(data2)
    assert parsed2["items"][1].in_stock is False
    assert parsed2["items"][1].price_rub is None
    assert parsed2["items"][1].wholesale_tiers == []


# ------------------------------------------------------------- card parser ----


@pytest.mark.req("R-NO-FABRICATION", "R-NO-PERSONAL-DATA", "R-METRO-CONNECTOR", "R-METRO-CONNECTOR.prices")
def test_parse_card_real_fixtures_and_review_privacy() -> None:
    res = parser.parse_card_payload(load_json("card_milk_tiers_live.json"))
    assert res["status"] == "ok"
    card = res["card"]
    assert card is not None
    assert card["article"] == "116033"
    assert card["brand"] == "ЭКОНИВА"
    assert card["category"] == "Молоко"
    assert card["price_rub"] == 119.0
    assert card["old_price_rub"] == 129.0
    assert card["offline_price_rub"] == 114.0
    assert card["wholesale_price_rub"] == 102.0
    assert card["rating"] == 4.83
    assert card["rating_count"] == 26
    assert card["review_count"] == 11
    assert len(card["reviews"]) == 3
    assert len(card["specs"]) >= 20
    assert card["barcodes"] == ["4680017923521"]

    # Injecting personal fields in raw payload must never surface in parsed MetroReviewOut
    poisoned = copy.deepcopy(load_json("card_milk_tiers_live.json"))
    poisoned["data"]["search"]["products"]["products"][0]["Reviews"]["reviews"][0]["phone"] = "+79001112233"
    poisoned["data"]["search"]["products"]["products"][0]["Reviews"]["reviews"][0]["user_name"] = "Иван Иванов"
    res2 = parser.parse_card_payload(poisoned)
    dump = json.dumps([r.model_dump() for r in res2["card"]["reviews"]], ensure_ascii=False)
    assert "+79001112233" not in dump
    assert "Иван Иванов" not in dump

    cheese = parser.parse_card_payload(load_json("card_cheese_weight_live.json"))
    assert cheese["status"] == "ok"
    assert cheese["card"]["price_rub"] == 507.6
    assert cheese["card"]["unit_price_rub"] == 1269.0
    assert cheese["card"]["weight_g"] == 400


@pytest.mark.req("R-METRO-CONNECTOR")
def test_parse_card_not_found_and_graphql_errors() -> None:
    assert (
        parser.parse_card_payload({"data": {"search": {"products": {"total": 0, "products": []}}}})["status"]
        == "not_found"
    )
    assert parser.parse_card_payload({"errors": [{"message": "boom"}]})["status"] == "drift"
    assert parser.parse_search_payload({"errors": [{"message": "boom"}]})["status"] == "drift"
    assert parser.normalize_sort("price_asc") == "priceAsc"
    assert parser.normalize_sort("bogus") is None
    assert parser.parse_pack_measure("Молоко 1,5 л") == (None, 1500)
    assert parser.parse_pack_measure("Мука 2 кг") == (2000, None)
    assert parser.parse_pack_measure("Сыр 250 г") == (250, None)
    assert parser.parse_pack_measure("6 x 1 л") == (None, None)

    # Empty stocks list marks item out of stock with price_rub=None
    empty_stocks = copy.deepcopy(load_json("card_milk_tiers_live.json"))
    empty_stocks["data"]["search"]["products"]["products"][0]["stocks"] = []
    res_es = parser.parse_card_payload(empty_stocks)
    assert res_es["status"] == "ok"
    assert res_es["card"]["in_stock"] is False
    assert res_es["card"]["price_rub"] is None

    # Drifted dict/list values in barcodes never leak Python container repr()
    drifted = copy.deepcopy(load_json("card_milk_tiers_live.json"))
    drifted["data"]["search"]["products"]["products"][0]["barcodes"] = [{"bad": 1}, "4680017923521"]
    res_drifted = parser.parse_card_payload(drifted)
    assert res_drifted["card"]["barcodes"] == ["4680017923521"]

    # Wrong-SKU card payload mismatches expected article/slug and is rejected as drift
    mismatch_art = parser.parse_card_payload(
        load_json("card_milk_tiers_live.json"), expected_field="article", expected_value="9999999"
    )
    assert mismatch_art["status"] == "drift"
    mismatch_slug = parser.parse_card_payload(
        load_json("card_milk_tiers_live.json"), expected_field="slug", expected_value="wrong-slug"
    )
    assert mismatch_slug["status"] == "drift"

    # Multi-candidate response (size=2) selects the exact matching article instead of raw_list[0]
    two_items = copy.deepcopy(load_json("card_milk_tiers_live.json"))
    wrong_first = copy.deepcopy(two_items["data"]["search"]["products"]["products"][0])
    wrong_first["article"] = 9999999
    wrong_first["slug"] = "other-milk-slug"
    two_items["data"]["search"]["products"]["products"].insert(0, wrong_first)
    picked = parser.parse_card_payload(two_items, expected_field="article", expected_value="116033")
    assert picked["status"] == "ok" and picked["card"]["article"] == "116033"
