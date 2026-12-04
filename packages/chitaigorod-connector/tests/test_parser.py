"""Pure offline parser tests for Chitai-gorod (chitai-gorod.ru) against real captured fixtures."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from chitaigorod_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ------------------------------------------------------------ URL / ID input --


@pytest.mark.req("R-NAV-HOSTS.invariant")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2926100", ("book-2926100", "2926100")),
        ("master-i-margarita-roman-2926100", ("master-i-margarita-roman-2926100", "2926100")),
        (
            "https://www.chitai-gorod.ru/product/master-i-margarita-roman-2926100",
            ("master-i-margarita-roman-2926100", "2926100"),
        ),
        (
            "https://chitai-gorod.ru/product/master-i-margarita-roman-2926100/",
            ("master-i-margarita-roman-2926100", "2926100"),
        ),
        (
            "https://www.chitai-gorod.ru/product/master-i-margarita-roman-2926100?utm_source=test#top",
            ("master-i-margarita-roman-2926100", "2926100"),
        ),
        ("www.chitai-gorod.ru/product/book-2926100", ("book-2926100", "2926100")),
    ],
)
def test_extract_product_slug_accepts_valid_inputs(raw: str, expected: tuple[str, str]) -> None:
    assert parser.extract_product_slug(raw) == expected


@pytest.mark.req("R-NAV-HOSTS.invariant")
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "0",
        "02926100",
        "-2926100",
        "https://evil.com/product/master-i-margarita-2926100",
        "https://web-agr.chitai-gorod.ru/product/master-i-margarita-2926100",
        "https://www.chitai-gorod.ru@evil.com/product/master-i-margarita-2926100",
        "https://www.chitai-gorod.ru.evil.com/product/master-i-margarita-2926100",
        "https://www.chitai-gorod.ru/catalog/books-18030",
        "https://www.chitai-gorod.ru/product/no-digits-here",
        "https://www.chitai-gorod.ru/product/../../etc/passwd-123",
        "https://www.chitai-gorod.ru\\@evil.com/product/book-2926100",
        "file:///product/book-2926100",
        "javascript:alert(1)",
        "//www.chitai-gorod.ru/product/book-2926100",
    ],
)
def test_extract_product_slug_rejects_foreign_and_malformed_inputs(bad: str) -> None:
    assert parser.extract_product_slug(bad) is None


# ----------------------------------------------------------- search captures --


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
def test_parse_search_master_live_fixture() -> None:
    payload = load_json("search_master_live.json")
    parsed = parser.parse_search_payload(payload)

    assert parsed["total_available"] == 306
    assert len(parsed["items"]) == 5
    first = parsed["items"][0]
    assert first["product_id"] == "2926100"
    assert first["slug"] == "master-i-margarita-roman-2926100"
    assert first["title"] == "Мастер и Маргарита: роман"
    assert first["authors"] == ["Михаил Афанасьевич Булгаков"]
    assert first["publisher"] == "АСТ"
    assert first["series"] == "Эксклюзив: Русская классика"
    assert first["binding"] == "Мягкий переплёт"
    assert first["year_publishing"] is None  # upstream 0 must become None
    assert first["price_rub"] == 319.0
    assert first["old_price_rub"] == 389.0
    assert first["discount_percent"] == 18
    assert first["availability_status"] == "canBuy"
    assert first["in_stock"] is True
    assert first["offline_only"] is False
    assert first["stock_quantity"] == 825
    assert first["rating"] == 4.74
    assert first["review_count"] == 1522
    assert first["vote_count"] == 2831
    assert first["url"] == "https://www.chitai-gorod.ru/product/master-i-margarita-roman-2926100"
    assert first["image"].startswith("https://content.img-gorod.ru/")


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
def test_parse_search_empty_live_fixture() -> None:
    payload = load_json("search_empty_live.json")
    parsed = parser.parse_search_payload(payload)

    assert parsed["total_available"] == 0
    assert parsed["items"] == []
    assert parsed["parser_warnings"] == []


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_search_mixed_stock_blanks_stale_oos_prices() -> None:
    payload = load_json("search_mixed_stock_live.json")
    parsed = parser.parse_search_payload(payload)

    by_id = {row["product_id"]: row for row in parsed["items"]}

    # Online in-stock item keeps real price
    in_stock = by_id["2558081"]
    assert in_stock["availability_status"] == "canBuy"
    assert in_stock["in_stock"] is True
    assert in_stock["price_rub"] == 4699.0
    assert in_stock["old_price_rub"] == 5639.0

    # Offline-only item flags offline_only=True and preserves retail price
    offline = by_id["2485570"]
    assert offline["availability_status"] == "offline"
    assert offline["in_stock"] is True
    assert offline["offline_only"] is True
    assert offline["price_rub"] == 4699.0

    # Out-of-stock canSubscribe item NEVER leaks stale JSON price (3496) or 0
    oos = by_id["2885923"]
    assert oos["availability_status"] == "canSubscribe"
    assert oos["in_stock"] is False
    assert oos["price_rub"] is None
    assert oos["old_price_rub"] is None
    assert oos["discount_percent"] is None


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
def test_parse_search_price_asc_live_fixture() -> None:
    payload = load_json("search_price_asc_live.json")
    parsed = parser.parse_search_payload(payload)
    prices = [row["price_rub"] for row in parsed["items"] if row["price_rub"] is not None]
    assert prices == sorted(prices)
    assert prices[0] == 65.0


# ------------------------------------------------------------- card captures --


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
def test_parse_card_master_live_fixture() -> None:
    payload = load_json("card_master_live.json")
    parsed = parser.parse_card_payload(payload, expected_id="2926100")

    assert parsed["product_id"] == "2926100"
    assert parsed["slug"] == "master-i-margarita-roman-2926100"
    assert parsed["title"] == "Мастер и Маргарита: роман"
    assert parsed["authors"] == ["Михаил Афанасьевич Булгаков"]
    assert parsed["isbn"] == ["978-5-17-149175-8"]
    assert parsed["publisher"] == "АСТ"
    assert parsed["publisher_brand"] == "Neoclassic"
    assert parsed["series"] == "Эксклюзив: Русская классика"
    assert parsed["binding"] == "Мягкий переплёт"
    assert parsed["pages"] == 512
    assert parsed["weight_g"] == 256
    assert parsed["size"] == "2x11.6x18"
    assert parsed["age_restriction"] == "16+"
    assert parsed["year_publishing"] is None  # upstream "0" becomes None
    assert parsed["price_rub"] == 319.0
    assert parsed["old_price_rub"] == 389.0
    assert parsed["discount_percent"] == 18
    assert parsed["bonus_points"] == 47
    assert parsed["bonus_price_rub"] is None  # upstream bonusPrice=0 is absent
    assert parsed["offline_min_price_rub"] == 359.0
    assert parsed["offline_shop_count"] == 78
    assert parsed["in_stock"] is True
    assert parsed["offline_only"] is False
    assert parsed["rating"] == 4.74
    assert parsed["review_count"] == 1522
    assert parsed["vote_count"] == 2831
    assert parsed["category_path"] == [
        "Книги",
        "Художественная литература",
        "Российская литература",
        "Российская классическая проза",
    ]
    assert any(s["label"] == "ISBN" and s["value"] == "978-5-17-149175-8" for s in parsed["specs"])


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_card_out_of_stock_live_fixture_blanks_stale_price() -> None:
    payload = load_json("card_out_of_stock_live.json")
    parsed = parser.parse_card_payload(payload, expected_id="2885923")

    assert parsed["product_id"] == "2885923"
    assert parsed["isbn"] == ["978-5-353-09892-8"]
    assert parsed["availability_status"] == "canSubscribe"
    assert parsed["in_stock"] is False
    assert parsed["price_rub"] is None
    assert parsed["old_price_rub"] is None
    assert parsed["discount_percent"] is None
    assert parsed["offline_min_price_rub"] is None
    assert parsed["offline_shop_count"] is None


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
def test_parse_card_offline_live_fixture() -> None:
    payload = load_json("card_offline_live.json")
    parsed = parser.parse_card_payload(payload, expected_id="2485570")

    assert parsed["product_id"] == "2485570"
    assert parsed["isbn"] == ["978-5-353-07345-1"]
    assert parsed["availability_status"] == "offline"
    assert parsed["in_stock"] is True
    assert parsed["offline_only"] is True
    assert parsed["price_rub"] == 4699.0
    assert parsed["offline_min_price_rub"] == 4699.0
    assert parsed["offline_shop_count"] == 1


@pytest.mark.req("R-NO-FABRICATION")
def test_bonus_price_kept_separate_never_replaces_price_rub() -> None:
    payload = copy.deepcopy(load_json("card_master_live.json"))
    payload["data"]["bonusPrice"] = 270
    parsed = parser.parse_card_payload(payload, expected_id="2926100")

    assert parsed["price_rub"] == 319.0
    assert parsed["bonus_price_rub"] == 270.0
    assert parsed["bonus_points"] == 47


@pytest.mark.req("R-NO-FABRICATION")
def test_bonus_only_price_preserved_without_promoting_to_price_rub() -> None:
    price_rub, old_price, discount_pct, bonus_price, warnings = parser.resolve_prices(
        {"price": 0, "bonusPrice": 250},
        in_stock=True,
    )
    assert price_rub is None
    assert old_price is None
    assert discount_pct is None
    assert bonus_price == 250.0
    assert warnings == []


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.parametrize("bad_price", [0, -100, False, True, None, "", "0 ₽", "бесплатно", float("nan")])
def test_invalid_prices_never_become_zero(bad_price: Any) -> None:
    payload = copy.deepcopy(load_json("card_master_live.json"))
    payload["data"]["price"] = bad_price
    payload["data"]["oldPrice"] = 0
    parsed = parser.parse_card_payload(payload, expected_id="2926100")
    assert parsed["price_rub"] is None
    assert parsed["old_price_rub"] is None


@pytest.mark.req("R-NO-FABRICATION")
def test_unrated_book_returns_none_rating() -> None:
    payload = copy.deepcopy(load_json("card_master_live.json"))
    payload["data"]["rating"] = {"count": "0", "reviews": 0, "votes": 0}
    parsed = parser.parse_card_payload(payload, expected_id="2926100")
    assert parsed["rating"] is None
    assert parsed["review_count"] == 0
    assert parsed["vote_count"] == 0


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
def test_card_id_mismatch_and_drift_raise_value_error() -> None:
    payload = load_json("card_master_live.json")
    with pytest.raises(ValueError, match="mismatch"):
        parser.parse_card_payload(payload, expected_id="1111111")

    with pytest.raises(ValueError):
        parser.parse_search_payload({"unexpected": True})

    with pytest.raises(ValueError):
        parser.parse_card_payload({"data": {"id": 2926100}}, expected_id="2926100")


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
def test_challenge_detector_identifies_ddos_guard_and_ignores_json() -> None:
    assert parser.looks_like_challenge("<html><title>DDoS-Guard</title>Checking your browser</html>") is True
    assert parser.looks_like_challenge('{"data": {}}') is False
