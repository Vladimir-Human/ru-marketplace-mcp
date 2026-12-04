"""Offline unit tests for Regard's pure parser against real captured JSON fixtures."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from regard_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ------------------------------------------------------- captured fixtures ----


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_search_ryzen_fixture() -> None:
    parsed = parser.parse_search_payload(load_json("search_ryzen_live.json"))

    assert parsed["total_available"] == 1
    assert parsed["inaccurate"] is False
    assert parsed["parser_warnings"] == []
    assert len(parsed["items"]) == 1

    item = parsed["items"][0]
    assert item["product_id"] == "702624"
    assert item["title"] == "Процессор AMD Ryzen 7 9700X OEM"
    assert item["brand"] == "AMD"
    assert item["mpn"] == "100-000001404"
    assert item["price_rub"] == 23990.0
    assert item["old_price_rub"] is None
    assert item["discount_percent"] is None
    assert item["in_stock"] is True
    assert item["rating"] == 5.0
    assert item["review_count"] == 19
    assert item["url"] == "https://www.regard.ru/product/702624/processor-amd-ryzen-7-9700x-oem"
    assert item["image"] == "https://www.regard.ru/api/site/cacheimg/goods/6188847/320"
    assert "<noindex>" not in item["brief"]
    assert "AM5" in item["brief"]


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_search_i5_cost_sorted_fixture() -> None:
    parsed = parser.parse_search_payload(load_json("search_i5_cost_live.json"))

    assert parsed["total_available"] == 2
    assert [row["product_id"] for row in parsed["items"]] == ["83145", "83907"]
    assert [row["price_rub"] for row in parsed["items"]] == [21700.0, 22830.0]
    assert parsed["items"][0]["rating"] == 4.9
    assert parsed["items"][0]["review_count"] == 31


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_search_discount_and_unrated_fixture() -> None:
    """Active promo moves discounted_price into price_rub, base price into old_price_rub,
    and maps 0-review / 0-star items to rating=None (never 0.0)."""
    parsed = parser.parse_search_payload(load_json("search_discount_live.json"))

    assert len(parsed["items"]) == 2
    first, second = parsed["items"]

    assert first["product_id"] == "749684"
    assert first["price_rub"] == 12348.0
    assert first["old_price_rub"] == 13720.0
    assert first["discount_percent"] == 10
    assert first["rating"] is None
    assert first["review_count"] == 0

    assert second["product_id"] == "1066134"
    assert second["price_rub"] == 11871.0
    assert second["old_price_rub"] == 13190.0
    assert second["discount_percent"] == 10
    assert second["rating"] is None
    assert second["review_count"] == 0


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_search_empty_fixture() -> None:
    parsed = parser.parse_search_payload(load_json("search_empty_live.json"))

    assert parsed["items"] == []
    assert parsed["total_available"] == 0
    assert parsed["inaccurate"] is True
    assert parsed["search_step"] == 8


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_card_ryzen_fixture() -> None:
    parsed = parser.parse_card_payload(load_json("card_ryzen_live.json"), http_status=200, requested_id="702624")

    assert parsed["status"] == "ok"
    assert parsed["product_id"] == "702624"
    assert parsed["title"] == "Процессор AMD Ryzen 7 9700X OEM"
    assert parsed["brand"] == "AMD"
    assert parsed["mpn"] == "100-000001404"
    assert parsed["price_rub"] == 23990.0
    assert parsed["old_price_rub"] is None
    assert parsed["in_stock"] is True
    assert parsed["category_path"] == ["Комплектующие для ПК", "Процессоры"]
    assert "Хит продаж" in parsed["badges"]
    assert parsed["description"].startswith("Процессор AMD Ryzen 7 9700X OEM")
    assert any(s["label"] == "Socket" and s["value"] == "AM5" for s in parsed["specs"])
    assert any(s["label"] == "Тактовая частота" and "&nbsp" not in s["value"] for s in parsed["specs"])


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_card_discount_fixture() -> None:
    parsed = parser.parse_card_payload(load_json("card_discount_live.json"), http_status=200, requested_id="1066134")

    assert parsed["status"] == "ok"
    assert parsed["price_rub"] == 11871.0
    assert parsed["old_price_rub"] == 13190.0
    assert parsed["discount_percent"] == 10
    assert parsed["rating"] is None
    assert parsed["review_count"] == 0
    assert "Акция" in parsed["badges"]


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_card_out_of_stock_http_410_hides_archived_price() -> None:
    """R-NO-FABRICATION: HTTP 410 card with show_flag=0 hides its archived raw price (48950)."""
    raw = load_json("card_out_of_stock_live.json")
    assert raw["price"] == 48950
    assert raw["show_flag"] == 0

    parsed = parser.parse_card_payload(raw, http_status=410, requested_id="705214")

    assert parsed["status"] == "ok"
    assert parsed["product_id"] == "705214"
    assert parsed["in_stock"] is False
    assert parsed["price_rub"] is None
    assert parsed["old_price_rub"] is None
    assert parsed["discount_percent"] is None
    assert parsed["alternative_mpns"] == ["100-100001404WOF", "100-100001404WOZ"]
    assert parsed["rating"] == 5.0
    assert parsed["review_count"] == 8


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_card_not_found_http_410() -> None:
    parsed = parser.parse_card_payload(load_json("card_not_found_live.json"), http_status=410, requested_id="999999999")

    assert parsed["status"] == "not_found"
    assert "не существует" in parsed["message"]


# ---------------------------------------------- price / decoy / drift guards --


@pytest.mark.req("R-REGARD-CONNECTOR")
@pytest.mark.parametrize(
    "bad_price",
    [
        None,
        0,
        -500,
        float("nan"),
        float("inf"),
        "",
        "0 ₽",
        "от 5 751 ₽/ мес.",
        "рассрочка 2 500 ₽",
        "бонус 192 ₽",
        "скидка 10%",
        "1 999 2 999 ₽",
        "-500 ₽",
    ],
)
def test_resolve_prices_rejects_null_zero_and_decoys(bad_price: Any) -> None:
    raw = {"price": bad_price, "price_old": 0, "discounted_price": None, "bonus": 192, "min_price_our": 590}
    price, old, disc, _warnings = parser.resolve_prices(raw, in_stock=True)

    assert price is None
    assert old is None
    assert disc is None


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_resolve_prices_flags_contradictory_discounted_price() -> None:
    raw = {"price": 10000, "discounted_price": 15000, "price_old": None}
    price, old, disc, warnings = parser.resolve_prices(raw, in_stock=True)

    assert price == 10000.0
    assert old is None
    assert disc is None
    assert any("price_conflict" in w for w in warnings)


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_card_rejects_product_id_mismatch() -> None:
    raw = load_json("card_ryzen_live.json")
    with pytest.raises(ValueError, match="card id mismatch"):
        parser.parse_card_payload(raw, http_status=200, requested_id="999999")


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_parse_search_rejects_drifted_envelope() -> None:
    with pytest.raises(ValueError, match="missing required 'data' list"):
        parser.parse_search_payload({"products": []})

    drifted = copy.deepcopy(load_json("search_ryzen_live.json"))
    drifted["data"] = [{"unexpected": "shape"}]
    with pytest.raises(ValueError, match="carry no product_id, title, or price"):
        parser.parse_search_payload(drifted)


# ---------------------------------------------------- input / host security ---


@pytest.mark.req("R-REGARD-CONNECTOR")
@pytest.mark.parametrize(
    ("raw_input", "expected"),
    [
        ("702624", "702624"),
        ("  702624  ", "702624"),
        ("https://www.regard.ru/product/702624/processor-amd-ryzen-7-9700x-oem", "702624"),
        ("https://www.regard.ru/product/702624/", "702624"),
        ("https://regard.ru/product/702624", "702624"),
        ("www.regard.ru/product/702624/slug-name", "702624"),
        ("/product/702624/processor-amd-ryzen-7-9700x-oem", "702624"),
    ],
)
def test_extract_product_id_accepts_valid_inputs(raw_input: str, expected: str) -> None:
    assert parser.extract_product_id(raw_input) == expected


@pytest.mark.req("R-REGARD-CONNECTOR")
@pytest.mark.parametrize(
    "hostile",
    [
        "",
        "   ",
        "0",
        "-702624",
        "702624/../../admin",
        "702624?x=1",
        "https://example.com/product/702624/",
        "https://www.regard.ru@example.com/product/702624/",
        "https://www.regard.ru.example.com/product/702624/",
        "https://evilregard.ru/product/702624/",
        "https://ozon.ru/product/702624/",
        "http://127.0.0.1:9222/product/702624/",
        "file:///product/702624/",
        "//example.com/product/702624/",
        "https://[/product/702624/",
        "https://www.regard.ru:notaport/product/702624/",
        "https://www.regard.ru/catalog/1001/processory",
        "https://www.regard.ru/product/702624/slug/extra",
        "https://www.regard.ru/product/abc/",
        "https://www.regard.ru\\@example.com/product/702624/",
    ],
)
def test_extract_product_id_rejects_hostile_and_offhost_inputs(hostile: str) -> None:
    assert parser.extract_product_id(hostile) is None


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_product_and_image_urls_stay_on_regard_hosts() -> None:
    assert parser.product_url("702624", "../evil") == "https://www.regard.ru/product/702624"
    assert parser.product_url("702624", "processor-amd-ryzen-7-9700x-oem") == (
        "https://www.regard.ru/product/702624/processor-amd-ryzen-7-9700x-oem"
    )
    assert parser.product_url("evil", "slug") == ""
    assert parser.image_url("https://evil.example/img.jpg", None) == ""
    assert parser.image_url("/6188847", None) == "https://www.regard.ru/api/site/cacheimg/goods/6188847/320"


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_challenge_detector_separates_waf_from_plain_html() -> None:
    assert parser.looks_like_challenge("<html><title>Just a moment...</title><div>DDoS-Guard</div></html>") is True
    assert parser.looks_like_challenge("<html><body><h1>Regard maintenance</h1></body></html>") is False
