"""Offline unit tests for the pure KNS HTML parser against real trimmed captures."""

from __future__ import annotations

from pathlib import Path

import pytest
from kns_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ------------------------------------------------------------ URL & slug ----


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("processor-intel-core-i5-14600kf-oem", "processor-intel-core-i5-14600kf-oem"),
        ("123456789012", "123456789012"),
        ("https://www.kns.ru/product/processor-intel-core-i5-14600kf-oem/", "processor-intel-core-i5-14600kf-oem"),
        ("https://kns.ru/product/123456789/", "123456789"),
        ("www.kns.ru/product/msi-b850m-pro/", "msi-b850m-pro"),
        ("/product/amd-ryzen-7-9700x-oem/", "amd-ryzen-7-9700x-oem"),
    ],
)
def test_extract_slug_accepts_valid_kns_slugs_and_urls(raw: str, expected: str) -> None:
    assert parser.extract_slug(raw) == expected


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.parametrize(
    "hostile",
    [
        "",
        "   ",
        "0",
        "000",
        "../../etc/passwd",
        "foo?bar=1",
        "foo/bar",
        "https://example.com/product/processor-intel-core-i5-14600kf-oem/",
        "https://www.kns.ru@example.com/product/foo/",
        "https://www.kns.ru.evil.com/product/foo/",
        "https://www.kns.ru/catalog/komplektuyuschie/",
        "file:///product/123456789/",
        "//evil.com/product/123456789/",
        "https://www.kns.ru\\@evil.com/product/foo/",
    ],
)
def test_extract_slug_rejects_hostile_and_off_host_inputs(hostile: str) -> None:
    assert parser.extract_slug(hostile) is None


def test_catalog_page_url_appends_or_replaces_page_segment() -> None:
    base = "https://www.kns.ru/catalog/komplektuyuschie/materinskie-platy/_chipset_amd-b850/"
    assert parser.catalog_page_url(base, 1) == base
    assert parser.catalog_page_url(base, 2) == base + "page2/"
    assert parser.catalog_page_url(base + "page2/", 3) == base + "page3/"


# ----------------------------------------------------------- search HTML ----


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-KNS-CONNECTOR", "R-KNS-CONNECTOR.prices")
def test_parse_search_extracts_real_capture_prices_and_roles() -> None:
    parsed = parser.parse_search(load("search_i5_14600k.html"), page=1)

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["total"] == 18
    assert parsed["page_count"] == 1
    assert parsed["has_next_page"] is False
    assert len(parsed["items"]) == 3

    first = parsed["items"][0]
    assert first["product_id"] == "707935"
    assert first["slug"] == "processor-intel-core-i5-14600kf-oem"
    assert first["title"] == "Процессор Intel Core i5 14600KF OEM"
    assert first["price_rub"] == 22725.0
    assert first["old_price_rub"] == 24997.0
    assert first["discount_percent"] == 9.09
    assert first["club_price_rub"] == 22611.0
    assert first["club_price_rub"] < first["price_rub"]
    assert first["in_stock"] is True
    assert first["availability"] == "в наличии"
    assert first["rating"] == 5.0
    assert first["review_count"] == 7
    assert first["url"] == "https://www.kns.ru/product/processor-intel-core-i5-14600kf-oem/"


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-KNS-CONNECTOR", "R-KNS-CONNECTOR.empty")
def test_parse_search_rejects_spec_offers_on_real_empty_capture() -> None:
    """KNS renders unrelated spec_offers items inside #glist when nothing matched."""
    html = load("search_empty.html")
    assert "spec_offers" in html  # guard the fixture actually contains the real trap

    parsed = parser.parse_search(html, page=1)

    assert parsed["status"] == parser.ParseStatus.EMPTY
    assert parsed["items"] == []
    assert parsed["total"] == 0


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.parametrize("bad_price", ["0", "-500", "от 5 751 руб/мес", "1 999 2 999", ""])
def test_parse_search_missing_zero_or_decoy_price_is_none_never_zero(bad_price: str) -> None:
    html = load("search_i5_14600k.html").replace("22\u00a0725", bad_price, 1)
    parsed = parser.parse_search(html, page=1)

    first = parsed["items"][0]
    assert first["price_rub"] is None
    assert first["price_rub"] != 0


def test_looks_like_captcha_ignores_normal_kns_error_report_script() -> None:
    normal_with_err_modal = '<div id="glist"></div><script>src="/captcha.aspx?width=163"</script>'
    assert parser.looks_like_captcha(normal_with_err_modal) is False
    assert (
        parser.looks_like_captcha(
            "<html><body><div class='cf-browser-verification'>Just a moment...</div></body></html>"
        )
        is True
    )


# ------------------------------------------------------------- card HTML ----


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_card_extracts_real_capture_and_ignores_related_outside_tile() -> None:
    html = load("card_i5_14600kf.html")
    # Confirm the outside related product (695947, 10 312) sits in the fixture.
    assert "695947" in html and "10\u00a0312" in html

    parsed = parser.parse_card(html, slug="processor-intel-core-i5-14600kf-oem")

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["product_id"] == "707935"
    assert parsed["title"] == "Процессор Intel Core i5 14600KF OEM"
    assert parsed["brand"] == "Intel"
    assert parsed["price_rub"] == 22725.0
    assert parsed["club_price_rub"] == 22611.0
    assert parsed["old_price_rub"] == 24997.0
    assert parsed["discount_percent"] == 9.09
    assert "НДС" in parsed["vat_note"]
    assert parsed["in_stock"] is True
    assert "наличии" in parsed["availability"].lower()
    assert parsed["rating"] == 5.0
    assert parsed["review_count"] == 7
    assert parsed["url"] == "https://www.kns.ru/product/processor-intel-core-i5-14600kf-oem/"


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_card_sold_out_capture_reports_in_stock_false() -> None:
    parsed = parser.parse_card(load("card_sold_out.html"), slug="materinskaya-plata-msi-b850m-gaming-plus-wifi6e")

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["price_rub"] == 19377.0
    assert parsed["old_price_rub"] == 22089.0
    assert parsed["discount_percent"] == 12.28
    assert parsed["in_stock"] is False
    assert parsed["availability"] == "Ожидается"


def test_parse_card_returns_empty_card_on_unrecognisable_html() -> None:
    assert parser.parse_card("<html><body>redesigned page</body></html>")["status"] == parser.ParseStatus.EMPTY_CARD


def test_parse_search_pagination_past_end_returns_empty_not_drift() -> None:
    html = '<div class="pagination" data-totalrecords="18" data-pgsize="32"></div><div id="glist"></div>'
    past_end = parser.parse_search(html, page=2)
    assert past_end["status"] == parser.ParseStatus.EMPTY
    assert past_end["items"] == []
    assert past_end["total"] == 18
    assert past_end["page_count"] == 1
    assert past_end["has_next_page"] is False

    # Page 1 with total=18 and 0 parsed items IS real markup drift, not empty.
    drift = parser.parse_search(html, page=1)
    assert drift["status"] == parser.ParseStatus.NO_PRODUCTS_FOUND
