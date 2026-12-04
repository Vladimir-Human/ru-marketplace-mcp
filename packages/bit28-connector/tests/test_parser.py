"""Pure offline parser and input-validation tests for 28BIT.ru.

Exercises ``bit28_connector.parser`` directly against real trimmed live HTML
captures (zero network, zero mocks).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from bit28_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ------------------------------------------------------------------ search ----


@pytest.mark.req("R-BIT28-CONNECTOR", "R-NO-FABRICATION")
def test_parse_search_reads_prices_compare_zero_and_ignores_bonus_decoys() -> None:
    parsed = parser.parse_search(load("search_9700x.html"), page=1)

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["query"] == "Ryzen 7 9700X"
    assert parsed["total_available"] == 16
    assert parsed["page_count"] == 1
    assert parsed["has_next_page"] is False
    assert len(parsed["items"]) == 3

    cpu = parsed["items"][0]
    assert cpu["product_id"] == "27177"
    assert cpu["sku"] == "29128"
    assert cpu["slug"] == "protsessor-amd-ryzen-7-9700x-oem-100-000001404"
    assert cpu["title"] == "Процессор AMD Ryzen 7 9700X OEM 100-000001404"
    assert cpu["brand"] == "AMD"
    assert cpu["warranty"] == "12 мес."
    # Price must be 20 990 ₽, NEVER bonus tooltip decoys (300 ₽ / 1 ₽).
    assert cpu["price_rub"] == 20990.0
    assert cpu["price_old_rub"] == 25820.0
    assert cpu["price_kind"] == "cash"
    assert cpu["bonus_points"] == 70
    assert cpu["in_stock"] is True
    assert cpu["availability_text"] == "В наличии"
    assert cpu["rating"] == 5.0
    assert cpu["review_count"] == 3
    assert cpu["url"] == "https://28bit.ru/protsessor-amd-ryzen-7-9700x-oem-100-000001404/"
    assert "124827" in cpu["image"]

    # Unrated tile renders "0.0" + empty star + 0 reviews -> rating MUST be None, image dummy.svg -> "".
    pc1 = parsed["items"][1]
    assert pc1["product_id"] == "46816"
    assert pc1["price_rub"] == 171000.0
    assert pc1["price_old_rub"] == 194710.0
    assert pc1["rating"] is None
    assert pc1["review_count"] == 0
    assert pc1["image"] == ""

    # Upstream literal "0 ₽" compare price MUST coerce to None, never 0.
    pc2 = parsed["items"][2]
    assert pc2["product_id"] == "46818"
    assert pc2["price_rub"] == 275000.0
    assert pc2["price_old_rub"] is None


@pytest.mark.req("R-BIT28-CONNECTOR", "R-NO-FABRICATION")
def test_parse_search_handles_out_of_stock_and_pagination() -> None:
    parsed = parser.parse_search(load("search_rtx3060_oos.html"), page=1)

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["has_next_page"] is True
    assert parsed["page_count"] >= 2
    assert len(parsed["items"]) == 2

    in_item, oos_item = parsed["items"]
    assert in_item["in_stock"] is True
    assert in_item["price_rub"] == 39990.0

    assert oos_item["product_id"] == "29306"
    assert oos_item["in_stock"] is False
    assert oos_item["availability_text"] == "Нет в наличии"
    assert oos_item["price_rub"] is None
    assert oos_item["price_kind"] is None


@pytest.mark.req("R-BIT28-CONNECTOR")
def test_parse_search_recognizes_empty_results_challenge_and_drift() -> None:
    empty = parser.parse_search(load("search_empty.html"), page=1)
    assert empty["status"] == parser.ParseStatus.EMPTY_RESULTS
    assert empty["total_available"] == 0
    assert empty["items"] == []

    challenge = parser.parse_search("<html><head><title>Just a moment...</title></head><body>ddos-guard</body></html>")
    assert challenge["status"] == parser.ParseStatus.CHALLENGE

    drift = parser.parse_search("<html><body><main><div>completely redesigned page</div></main></body></html>")
    assert drift["status"] == parser.ParseStatus.NO_CONTENT


# -------------------------------------------------------------------- card ----


@pytest.mark.req("R-BIT28-CONNECTOR", "R-NO-FABRICATION", "R-NO-PERSONAL-DATA")
def test_parse_card_reads_buy_panel_payment_specs_and_author_free_reviews() -> None:
    parsed = parser.parse_card(
        load("card_9700x.html"),
        slug="protsessor-amd-ryzen-7-9700x-oem-100-000001404",
        url="https://28bit.ru/protsessor-amd-ryzen-7-9700x-oem-100-000001404/",
    )

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["product_id"] == "27177"
    assert parsed["sku"] == "29128"
    assert parsed["title"] == "Процессор AMD Ryzen 7 9700X OEM 100-000001404"
    assert parsed["brand"] == "AMD"
    assert parsed["warranty"] == "12 мес."
    assert parsed["mpn"] == "100-000001404"
    # Buy-panel price is 20 990 ₽ — NOT +350 ₽ service, NOT 100 ₽ pickup discount, NOT 300 ₽ tooltip.
    assert parsed["price_rub"] == 20990.0
    assert parsed["price_old_rub"] == 25820.0
    assert parsed["pickup_discount_rub"] == 100.0
    assert parsed["bonus_points"] == 70
    assert parsed["price_kind"] == "cash"
    assert "наличными" in parsed["payment_summary"].lower()
    assert parsed["in_stock"] is True
    assert parsed["availability_text"] == "В наличии"
    assert parsed["delivery_text"] == "сегодня"
    assert parsed["rating"] == 5.0
    assert parsed["review_count"] == 3
    # Tooltip help text must be excluded from spec key names.
    assert "Бренд" in parsed["specs"]
    assert parsed["specs"]["Бренд"] == "AMD"
    assert parsed["specs"]["Сокет"] == "AM5"
    # Reviews omit author completely.
    assert len(parsed["reviews"]) == 3
    for rev in parsed["reviews"]:
        assert set(rev.keys()) == {"rating", "date", "comment"}
        assert rev["rating"] == 5
        assert rev["date"]


@pytest.mark.req("R-BIT28-CONNECTOR", "R-NO-FABRICATION")
def test_parse_card_out_of_stock_ignores_stale_schema_offer_price() -> None:
    """Out-of-stock card has empty buy panel + stale schema.org price=38390 (Discontinued)."""
    html = load("card_oos.html")
    assert 'content="38390"' in html  # prove the stale schema.org trap is really in the fixture

    parsed = parser.parse_card(
        html,
        slug="videokarta-sinotex-ninja-nf306ti86f-geforce-rtx-3060-ti-8gb_1",
        url="https://28bit.ru/videokarta-sinotex-ninja-nf306ti86f-geforce-rtx-3060-ti-8gb_1/",
    )

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["in_stock"] is False
    assert parsed["availability_text"] == "Нет в наличии"
    assert parsed["price_rub"] is None
    assert parsed["price_kind"] is None
    # Hidden bonus panel (style="display:none") must NOT be emitted.
    assert parsed["bonus_points"] is None
    assert parsed["brand"] == "SINOTEX"


# -------------------------------------------------------- input validation ----


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-BIT28-CONNECTOR")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("29128", ("29128", None)),
        ("27177", ("27177", None)),
        (
            "protsessor-amd-ryzen-7-9700x-oem-100-000001404",
            (None, "protsessor-amd-ryzen-7-9700x-oem-100-000001404"),
        ),
        (
            "/videokarta-sinotex-ninja-nf306ti86f-geforce-rtx-3060-ti-8gb_1/",
            (None, "videokarta-sinotex-ninja-nf306ti86f-geforce-rtx-3060-ti-8gb_1"),
        ),
        (
            "https://28bit.ru/protsessor-amd-ryzen-7-9700x-oem-100-000001404/",
            (None, "protsessor-amd-ryzen-7-9700x-oem-100-000001404"),
        ),
        (
            "https://www.28bit.ru/materinskaya-plata-msi-mpg-b850-edge-ti-wifi/?utm=1",
            (None, "materinskaya-plata-msi-mpg-b850-edge-ti-wifi"),
        ),
    ],
)
def test_parse_card_target_accepts_valid_bit28_inputs(raw: str, expected: tuple[str | None, str | None]) -> None:
    assert parser.parse_card_target(raw) == expected


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-BIT28-CONNECTOR")
@pytest.mark.parametrize(
    "hostile",
    [
        "",
        "   ",
        "0",
        "000",
        "https://example.com/protsessor-amd-ryzen-7-9700x/",
        "https://28bit.ru@example.com/protsessor-amd-ryzen-7-9700x/",
        "https://28bit.ru.example.com/protsessor-amd-ryzen-7-9700x/",
        "http://127.0.0.1:9222/json/version",
        "file:///protsessor-amd-ryzen-7-9700x/",
        "//evil.example/protsessor-amd-ryzen-7-9700x/",
        "ozon.ru/product/123456/",
        "https://28bit.ru/cart/",
        "https://28bit.ru/my/",
        "https://28bit.ru/search/",
        "https://28bit.ru/category/protsessory/",
        "cart",
        "my",
        "../admin",
    ],
)
def test_parse_card_target_rejects_hostile_and_reserved_inputs(hostile: str) -> None:
    with pytest.raises(ValueError):
        parser.parse_card_target(hostile)
