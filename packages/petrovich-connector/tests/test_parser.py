"""Pure offline parser tests for Petrovich (petrovich.ru) against real captured fixtures."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from petrovich_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ------------------------------------------------------------ URL / ID input --


@pytest.mark.req("R-NAV-HOSTS.invariant")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("612668", "612668"),
        ("https://moscow.petrovich.ru/product/612668/", "612668"),
        ("https://spb.petrovich.ru/product/612668/?from=share_app", "612668"),
        ("https://petrovich.ru/product/612668", "612668"),
        ("moscow.petrovich.ru/product/612668/", "612668"),
    ],
)
def test_extract_product_id_accepts_valid_inputs(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw) == expected


@pytest.mark.req("R-NAV-HOSTS.invariant")
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "0",
        "0612668",
        "-612668",
        "https://evil.com/product/612668/",
        "https://api.petrovich.ru/product/612668/",
        "https://moscow.petrovich.ru@evil.com/product/612668/",
        "https://moscow.petrovich.ru.evil.com/product/612668/",
        "https://moscow.petrovich.ru/catalog/9576141/",
        "https://moscow.petrovich.ru/product/../../etc/passwd",
        "https://moscow.petrovich.ru\\@evil.com/product/612668/",
        "file:///product/612668/",
        "javascript:alert(1)",
        "//moscow.petrovich.ru/product/612668/",
    ],
)
def test_extract_product_id_rejects_foreign_and_malformed_inputs(bad: str) -> None:
    assert parser.extract_product_id(bad) is None


# ----------------------------------------------------------- search captures --


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
def test_parse_search_makita_live_fixture() -> None:
    payload = load_json("search_makita_live.json")
    parsed = parser.parse_search_payload(payload)

    assert parsed["total_available"] == 33
    assert len(parsed["items"]) == 5

    first = parsed["items"][0]
    assert first["product_id"] == "612668"
    assert first["title"] == "Шуруповерт аккумуляторный Makita LXT DDF083Z 18 В без АКБ и ЗУ"
    assert first["brand"] == "Makita"
    assert first["mpn"] == "DDF083Z"
    assert first["price_rub"] == 9590.0
    assert first["card_price_rub"] is None  # gold == retail -> no separate club discount
    assert first["old_price_rub"] is None
    assert first["unit"] == "шт"
    assert first["in_stock"] is True
    assert first["supply_on_order"] is True
    assert first["supply_days"] == 4
    assert first["rating"] == 4.95
    assert first["review_count"] == 26
    assert first["url"] == "https://moscow.petrovich.ru/product/612668/"
    assert first["image"].startswith("https://cs.p-static.ru/")

    promo = parsed["items"][1]
    assert promo["product_id"] == "940403"
    assert promo["price_rub"] == 8600.0
    assert promo["old_price_rub"] == 13990.0
    assert promo["discount_percent"] == 39
    assert promo["card_price_rub"] is None


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_search_separates_petrovich_card_club_price_from_retail() -> None:
    payload = load_json("search_club_price_live.json")
    parsed = parser.parse_search_payload(payload)
    by_id = {row["product_id"]: row for row in parsed["items"]}

    # Regular == gold -> card_price_rub is None
    equal = by_id["149143"]
    assert equal["price_rub"] == 639.0
    assert equal["card_price_rub"] is None

    # Regular retail = 603, Карта Петрович gold = 589 -> strictly separated!
    club = by_id["903264"]
    assert club["price_rub"] == 603.0
    assert club["card_price_rub"] == 589.0

    club2 = by_id["1130647"]
    assert club2["price_rub"] == 583.0
    assert club2["card_price_rub"] == 565.0


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_search_separates_primary_pack_unit_and_alt_sqm_unit() -> None:
    payload = load_json("search_alt_unit_live.json")
    parsed = parser.parse_search_payload(payload)
    by_id = {row["product_id"]: row for row in parsed["items"]}

    tile = by_id["1084188"]
    assert tile["unit"] == "упак"
    assert tile["price_rub"] == 1699.68
    assert tile["card_price_rub"] == 1650.48
    assert tile["alt_unit"] == "м2"
    assert tile["alt_unit_price_rub"] == 1071.0
    assert tile["alt_unit_card_price_rub"] == 1040.0


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
def test_parse_search_empty_live_fixture_handles_null_products() -> None:
    payload = load_json("search_empty_live.json")
    parsed = parser.parse_search_payload(payload)

    assert parsed["items"] == []
    assert parsed["total_available"] == 0
    assert parsed["parser_warnings"] == []


# ------------------------------------------------------------- card captures --


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
def test_parse_card_makita_live_fixture() -> None:
    payload = load_json("card_makita_live.json")
    parsed = parser.parse_card_payload(payload, requested_id="612668")

    assert parsed["product_id"] == "612668"
    assert parsed["title"] == "Шуруповерт аккумуляторный Makita LXT DDF083Z 18 В без АКБ и ЗУ"
    assert parsed["brand"] == "Makita"
    assert parsed["mpn"] == "DDF083Z"
    assert parsed["price_rub"] == 9590.0
    assert parsed["card_price_rub"] is None
    assert parsed["old_price_rub"] is None
    assert parsed["unit"] == "шт"
    assert parsed["weight_kg"] == 0.9
    assert parsed["in_stock"] is True
    assert parsed["rating"] == 4.95
    assert parsed["review_count"] == 26
    assert parsed["category_path"] == [
        "Инструмент",
        "Электроинструмент",
        "Дрели и шуруповерты",
        "Шуруповерты",
        "Шуруповерты Makita",
    ]
    assert any(s["label"] == "Макс. крутящий момент" and "40" in s["value"] for s in parsed["specs"])
    assert "Makita DDF083Z" in parsed["description"]


@pytest.mark.req("R-NO-FABRICATION")
def test_out_of_stock_product_blanks_all_prices() -> None:
    payload = copy.deepcopy(load_json("card_makita_live.json"))
    payload["data"]["product"]["is_can_buy"] = False
    parsed = parser.parse_card_payload(payload, requested_id="612668")

    assert parsed["in_stock"] is False
    assert parsed["price_rub"] is None
    assert parsed["card_price_rub"] is None
    assert parsed["old_price_rub"] is None
    assert parsed["discount_percent"] is None


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.parametrize("bad_price", [0, -50, False, True, None, "", "0 ₽", float("nan")])
def test_invalid_prices_never_become_zero(bad_price: Any) -> None:
    payload = copy.deepcopy(load_json("card_makita_live.json"))
    payload["data"]["product"]["price"]["retail"] = bad_price
    payload["data"]["product"]["price"]["gold"] = bad_price
    parsed = parser.parse_card_payload(payload, requested_id="612668")

    assert parsed["price_rub"] is None
    assert parsed["card_price_rub"] is None


@pytest.mark.req("R-NO-FABRICATION")
def test_unrated_product_returns_none_rating() -> None:
    payload = copy.deepcopy(load_json("card_makita_live.json"))
    payload["data"]["product"]["rating"] = 0
    payload["data"]["product"]["review_count"] = 0
    parsed = parser.parse_card_payload(payload, requested_id="612668")

    assert parsed["rating"] is None
    assert parsed["review_count"] == 0


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
def test_card_id_mismatch_and_drift_raise_value_error() -> None:
    payload = load_json("card_makita_live.json")
    with pytest.raises(ValueError, match="mismatch"):
        parser.parse_card_payload(payload, requested_id="111111")

    with pytest.raises(ValueError):
        parser.parse_search_payload({"unexpected": True})

    with pytest.raises(ValueError):
        parser.parse_card_payload({"data": {"product": {"code": 612668}}}, requested_id="612668")


@pytest.mark.req("R-NO-FABRICATION")
def test_club_only_price_preserved_without_promoting_to_price_rub() -> None:
    prices = parser.resolve_prices(
        {
            "price": {"retail": None, "gold": 589},
            "has_alt_unit": True,
            "price_alt": {"retail": 0, "gold": 1040},
        },
        in_stock=True,
    )
    assert prices["price_rub"] is None
    assert prices["card_price_rub"] == 589.0
    assert prices["alt_unit_price_rub"] is None
    assert prices["alt_unit_card_price_rub"] == 1040.0


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
def test_challenge_detector_identifies_qrator_and_ignores_json() -> None:
    assert parser.looks_like_challenge('<script src="/__qrator/qauth.js"></script>') is True
    assert parser.looks_like_challenge('{"state":{"code":20001}}') is False
