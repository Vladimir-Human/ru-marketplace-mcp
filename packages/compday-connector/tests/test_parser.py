"""Pure offline parser and input-validation tests for CompDay.ru.

Exercises ``compday_connector.parser`` directly against real trimmed live HTML
captures (zero network, zero mocks).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from compday_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ------------------------------------------------------------------ search ----


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-NO-FABRICATION")
def test_parse_search_reads_all_item_classes_and_separates_cash_price() -> None:
    parsed = parser.parse_search(load("search_9700x.html"))

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["query"] == "Ryzen 7 9700X"
    assert parsed["total_available"] == 52
    # Trimmed capture keeps 2 `item active` rows + 1 non-active `item ` row (client-side page 2).
    assert len(parsed["items"]) == 3

    cpu = parsed["items"][0]
    assert cpu["product_id"] == "482304"
    assert cpu["title"] == "Процессор AMD Ryzen 7 9700X OEM"
    assert cpu["category_path"] == "komplektuyuszie/protsessory"
    assert cpu["url"] == "https://www.compday.ru/komplektuyuszie/protsessory/482304.htm"
    assert cpu["image"] == "https://compday.ru/files/reg/230x160/6180703.jpeg"
    # Search displays ONLY cash-discounted price; card/non-cash price stays None.
    assert cpu["price_rub"] is None
    assert cpu["price_cash_rub"] == 20490.0
    assert cpu["price_kind"] == "cash"
    assert cpu["in_stock"] is True

    # Non-active client-side-pager item (item[15] in full capture) must also parse.
    third = parsed["items"][2]
    assert third["product_id"] == "398759"
    assert third["price_cash_rub"] == 1123.0
    assert third["price_rub"] is None


@pytest.mark.req("R-COMPDAY-CONNECTOR")
def test_parse_search_recognizes_real_empty_search() -> None:
    parsed = parser.parse_search(load("search_empty.html"))

    assert parsed["status"] == parser.ParseStatus.EMPTY_RESULTS
    assert parsed["query"] == "xqjvpk8842"
    assert parsed["total_available"] == 0
    assert parsed["items"] == []


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-NO-FABRICATION")
def test_parse_search_coerces_zero_and_ambiguous_prices_to_none() -> None:
    html = load("search_9700x.html").replace("20 490", "0").replace("326 500", "1 999 2 999")
    parsed = parser.parse_search(html)

    assert parsed["status"] == parser.ParseStatus.OK
    zero_row = parsed["items"][0]
    assert zero_row["price_cash_rub"] is None
    assert zero_row["price_rub"] is None
    assert zero_row["price_kind"] is None

    ambig_row = parsed["items"][1]
    assert ambig_row["price_cash_rub"] is None
    assert ambig_row["price_cash_raw"] == "1 999 2 999"


@pytest.mark.req("R-COMPDAY-CONNECTOR")
def test_parse_search_detects_challenge_and_drift() -> None:
    challenge = parser.parse_search(
        "<html><head><title>Just a moment...</title></head><body>cf-challenge</body></html>"
    )
    assert challenge["status"] == parser.ParseStatus.CHALLENGE

    drift = parser.parse_search("<html><body><main><div>completely redesigned layout</div></main></body></html>")
    assert drift["status"] == parser.ParseStatus.NO_CONTENT


# -------------------------------------------------------------------- card ----


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-NO-FABRICATION")
def test_parse_card_separates_card_and_cash_prices_and_extracts_specs() -> None:
    parsed = parser.parse_card(
        load("card_482304.html"),
        fallback_url="https://www.compday.ru/komplektuyuszie/protsessory/482304.htm",
    )

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["product_id"] == "482304"
    assert parsed["title"] == "AMD Ryzen 7 9700X OEM"
    assert parsed["category_path"] == "komplektuyuszie/protsessory"
    assert parsed["price_rub"] == 23881.0
    assert parsed["price_cash_rub"] == 20490.0
    assert parsed["price_old_rub"] is None
    assert parsed["price_kind"] == "regular"
    assert parsed["in_stock"] is True
    assert parsed["availability_text"] == "Сегодня"
    assert parsed["url"] == "https://www.compday.ru/komplektuyuszie/protsessory/482304.htm"
    assert parsed["image"] == "https://compday.ru/files/reg/6180703.jpeg"
    assert parsed["specs"]["Линейка"] == "Ryzen 7"
    assert parsed["specs"]["Модель"] == "9700X"
    assert parsed["specs"]["Тактовая частота"] == "3800"


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-NO-FABRICATION")
def test_parse_card_motherboard_multi_day_availability() -> None:
    parsed = parser.parse_card(
        load("card_570621.html"),
        fallback_url="https://www.compday.ru/komplektuyuszie/materinskie-platy/570621.htm",
    )

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["product_id"] == "570621"
    assert parsed["title"] == "ASUS TUF GAMING B850-E WIFI"
    assert parsed["price_rub"] == 23770.0
    assert parsed["price_cash_rub"] == 20855.0
    assert parsed["in_stock"] is True
    assert parsed["availability_text"] == "через 1-2 дня"


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-NO-FABRICATION")
def test_parse_card_never_substitutes_cash_price_into_price_rub() -> None:
    # Remove b.card.price from real capture: price_rub must stay None, NOT borrow 20 490.
    html = load("card_482304.html").replace('<b class="card price" style="font-size: 28px">23 881</b>', "")
    parsed = parser.parse_card(html)

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["price_rub"] is None
    assert parsed["price_cash_rub"] == 20490.0
    assert parsed["price_kind"] == "cash"


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-NO-FABRICATION")
def test_parse_card_detects_out_of_stock_text() -> None:
    html = load("card_482304.html").replace(
        '<strong style="color: red">Сегодня</strong>',
        "<strong>Нет в наличии</strong>",
    )
    parsed = parser.parse_card(html)

    assert parsed["in_stock"] is False
    assert parsed["availability_text"] == "Нет в наличии"


# -------------------------------------------------------- input validation ----


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-COMPDAY-CONNECTOR")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("482304", ("482304", None)),
        ("/komplektuyuszie/protsessory/482304.htm", ("482304", "/komplektuyuszie/protsessory/482304.htm")),
        (
            "https://www.compday.ru/komplektuyuszie/protsessory/482304.htm",
            ("482304", "/komplektuyuszie/protsessory/482304.htm"),
        ),
        (
            "https://compday.ru/igrovye-kompyutery/556875.htm?ref=test",
            ("556875", "/igrovye-kompyutery/556875.htm"),
        ),
        (
            "www.compday.ru/komplektuyuszie/protsessory/482304.htm",
            ("482304", "/komplektuyuszie/protsessory/482304.htm"),
        ),
    ],
)
def test_parse_card_target_accepts_valid_compday_inputs(raw: str, expected: tuple[str, str | None]) -> None:
    assert parser.parse_card_target(raw) == expected


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-COMPDAY-CONNECTOR")
@pytest.mark.parametrize(
    "hostile",
    [
        "",
        "   ",
        "0",
        "000",
        "https://example.com/komplektuyuszie/protsessory/482304.htm",
        "https://www.compday.ru@example.com/komplektuyuszie/protsessory/482304.htm",
        "https://www.compday.ru.example.com/komplektuyuszie/protsessory/482304.htm",
        "http://127.0.0.1:9222/json/version",
        "file:///komplektuyuszie/protsessory/482304.htm",
        "//evil.example/komplektuyuszie/protsessory/482304.htm",
        "ozon.ru/product/123456/",
        "https://www.compday.ru/my/cart/482304.htm",
        "https://www.compday.ru/news/612.htm",
        "https://www.compday.ru/payment/",
        "/../my/482304.htm",
        "https://www.compday.ru/komplektuyuszie/482304.php",
    ],
)
def test_parse_card_target_rejects_hostile_and_non_product_inputs(hostile: str) -> None:
    with pytest.raises(ValueError):
        parser.parse_card_target(hostile)
