"""DOM and pure-Python tests for the OnlineTrade search extractor on real captured markup.

``fixtures/search_grid.html`` is trimmed verbatim tile markup captured on
2026-12-04 from https://www.onlinetrade.ru/sitesearch.html?query=Intel+Core+i5-14600K
(provenance: ``fixtures/search_grid.provenance.json``).
``fixtures/search_empty.html`` is trimmed verbatim empty-search markup from
https://www.onlinetrade.ru/sitesearch.html?query=zzzznonexistent99999xyz.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp_core.domtest import JsdomUnavailable, run_extractor
from onlinetrade_connector import extract, server

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH_FIXTURE = FIXTURES / "search_grid.html"
EMPTY_FIXTURE = FIXTURES / "search_empty.html"
SEARCH_PAGE_URL = "https://www.onlinetrade.ru/sitesearch.html?query=Intel+Core+i5-14600K"

# (product_id, title_prefix, regular_price, old_price, mpn, rating, review_count)
EXPECTED = [
    ("3954067", "Процессор INTEL Core i5-14600KF LGA1700 OEM", 23149.0, None, "CM8071504821014", 5.0, 7),
    ("3971487", "Процессор INTEL Core i5-14600K LGA1700 OEM", 23899.0, None, "CM8071504821015", 5.0, 2),
]

# Non-price traps present verbatim inside the captured tiles:
# ON-bonus cashback (347 ₽, 358 ₽), discount badge (-7%), review counts (7, 2),
# and 7-digit SKU codes (3954067, 3971487) + internal basket IDs (2803050, 2818505).
NON_PRICE_NUMBERS = {7.0, 2.0, 347.0, 358.0, 3954067.0, 3971487.0, 2803050.0, 2818505.0}


def _extract(js_source: str, fixture: Path = SEARCH_FIXTURE, page_url: str = SEARCH_PAGE_URL) -> dict:
    try:
        return run_extractor(js_source, fixture, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


def _extract_inline(html: str, page_url: str = SEARCH_PAGE_URL) -> dict:
    source = (
        "() => { document.documentElement.innerHTML = "
        + json.dumps(html)
        + "; return ("
        + server._SEARCH_EXTRACT_JS
        + ")(); }"
    )
    return _extract(source, fixture=SEARCH_FIXTURE, page_url=page_url)


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
@pytest.mark.req("R-ONLINETRADE-CONNECTOR", "R-ONLINETRADE-CONNECTOR.prices")
def test_search_fixture_parses_exact_ground_truth_in_jsdom() -> None:
    payload = _extract(server._SEARCH_EXTRACT_JS)
    assert payload["servicepipe_wall"] is False
    assert payload["empty_notice"] is False
    items = [server._search_item_from_tile(tile) for tile in payload["items"]]
    assert len(items) == len(EXPECTED)

    for got, (pid, title_prefix, price, old_price, mpn, rating, reviews) in zip(items, EXPECTED, strict=True):
        assert got.product_id == pid
        assert got.title and got.title.startswith(title_prefix)
        assert got.price_rub == price
        assert got.old_price_rub == old_price
        assert got.club_price_rub is None
        assert got.mpn == mpn
        assert got.rating == rating
        assert got.review_count == reviews
        assert got.is_available is True
        assert got.url and got.url.startswith("https://www.onlinetrade.ru/catalogue/")
        assert got.url.endswith(f"-{pid}.html")
        assert got.image_url and got.image_url.startswith("https://static.onlinetrade.ru/")


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_on_bonus_discount_and_sku_traps_never_enter_prices() -> None:
    """ON-бонусов: 347 ₽ / 358 ₽, -7%, and Код товара must never leak into prices."""
    payload = _extract(server._SEARCH_EXTRACT_JS)
    for tile in payload["items"]:
        all_candidates = tile["price_texts"]["attached"] + tile["price_texts"]["other"]
        assert all("347" not in c for c in all_candidates), f"ON-bonus leaked: {all_candidates}"
        assert all("358" not in c for c in all_candidates), f"ON-bonus leaked: {all_candidates}"
        price, old_price, club_price = extract.tile_prices(tile)
        assert price not in NON_PRICE_NUMBERS
        assert old_price not in NON_PRICE_NUMBERS
        assert club_price is None


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_empty_search_fixture_reports_positive_empty_notice() -> None:
    payload = _extract(
        server._SEARCH_EXTRACT_JS,
        fixture=EMPTY_FIXTURE,
        page_url="https://www.onlinetrade.ru/sitesearch.html?query=zzzznonexistent99999xyz",
    )
    assert payload["items"] == []
    assert payload["empty_notice"] is True
    assert payload["servicepipe_wall"] is False


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_club_price_stays_separate_from_regular_price_in_dom() -> None:
    html = """
    <head><title>Search</title></head>
    <body>
      <div class="goods__items">
        <div class="indexGoods__item">
          <a href="/catalogue/ssd-c294/samsung/ssd_990_pro-4001234.html" class="indexGoods__item__name">SSD 990 PRO</a>
          <div class="indexGoods__item__price">
            <span class="price regular">26 749 ₽</span>
            <span class="price club">24 900 ₽</span>
          </div>
          <div class="indexGoods__item__bonuses"><span class="ic__hasSet__onbonus">ON-бонусов: 401 ₽</span></div>
          <div class="indexGoods__item__manage"><a data-handler="buy" class="button__orange">Купить</a></div>
        </div>
        <div class="indexGoods__item">
          <a href="/catalogue/ssd-c294/samsung/ssd_club_only-4001235.html" class="indexGoods__item__name">SSD Club Only</a>
          <div class="indexGoods__item__price">
            <span class="price club">19 990 ₽</span>
          </div>
          <div class="indexGoods__item__manage"><a data-handler="buy" class="button__orange">Купить</a></div>
        </div>
      </div>
    </body>
    """
    payload = _extract_inline(html)
    items = [server._search_item_from_tile(tile) for tile in payload["items"]]
    assert len(items) == 2

    assert items[0].product_id == "4001234"
    assert items[0].price_rub == 26749.0
    assert items[0].club_price_rub == 24900.0

    # Club-only tile MUST keep price_rub=None (R-NO-FABRICATION, R-COMPARE-CONDITIONAL-PRICE).
    assert items[1].product_id == "4001235"
    assert items[1].price_rub is None
    assert items[1].club_price_rub == 19990.0


def test_search_extractor_uses_text_content_not_inner_text() -> None:
    code = "\n".join(line.split("//")[0] for line in server._SEARCH_EXTRACT_JS.splitlines())
    assert "innerText" not in code
    assert "textContent" in code


@pytest.mark.parametrize(
    ("html", "page_url"),
    [
        (
            "<head><title></title></head><body><h1>Разверните картинку правильно</h1>"
            '<div id="captcha-holder"></div></body>',
            "https://www.onlinetrade.ru/xpvnsulc/?back_location=https%3A%2F%2Fwww.onlinetrade.ru%2F",
        ),
        (
            '<head><title></title><script src="https://servicepipe.tech/loaders/abc.js"></script></head>'
            '<body><div id="id_spinner"><js-challenge-loader></js-challenge-loader></div></body>',
            SEARCH_PAGE_URL,
        ),
        (
            '<head><title></title></head><body><div id="id_spinner" class="spinner-container"></div></body>',
            SEARCH_PAGE_URL,
        ),
        (
            "<head><title>Доступ ограничен</title></head><body>Check browser</body>",
            SEARCH_PAGE_URL,
        ),
    ],
)
@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_search_extractor_detects_servicepipe_walls(html: str, page_url: str) -> None:
    payload = _extract_inline(html, page_url=page_url)
    assert payload["items"] == []
    assert server._is_servicepipe_wall(payload) is True


def test_search_extractor_empty_page_is_not_a_wall() -> None:
    payload = _extract_inline("<head><title></title></head><body></body>")
    assert payload["items"] == []
    assert payload["servicepipe_wall"] is False
    assert payload["empty_notice"] is False
    assert server._is_servicepipe_wall(payload) is False


def test_search_extractor_ignores_wall_words_in_product_titles() -> None:
    payload = _extract_inline(
        "<head><title>Онлайн Трейд</title></head><body>"
        '<div class="goods__items"><div class="indexGoods__item">'
        '<a href="/catalogue/books-c1/x/kniga_servicepipe_dostup-1234567.html" class="indexGoods__item__name">'
        "Книга ServicePipe Доступ ограничен</a>"
        '<div class="indexGoods__item__price"><span class="price regular">990 ₽</span></div>'
        "</div></div></body>"
    )
    assert payload["items"][0]["title"] == "Книга ServicePipe Доступ ограничен"
    assert payload["servicepipe_wall"] is False
    assert server._is_servicepipe_wall(payload) is False


# ---------------------------------------------------------------------------
# Pure-Python half: always runs even without Node/jsdom.
# ---------------------------------------------------------------------------


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_tile_prices_enforces_no_fabrication_and_club_separation() -> None:
    assert extract.tile_prices({"price_text": "23 149 ₽", "old_price_text": "24 949 ₽", "old_price_marked": True}) == (
        23149.0,
        24949.0,
        None,
    )
    assert extract.tile_prices({"price_text": None, "club_price_text": "21 900 ₽", "old_price_marked": True}) == (
        None,
        None,
        21900.0,
    )
    assert extract.tile_prices({"price_text": "23 149 ₽", "club_price_text": "21 900 ₽", "old_price_marked": True}) == (
        23149.0,
        None,
        21900.0,
    )
    # Decoy strings (instalment, bonus, discount) never parse as prices.
    assert extract.tile_prices(
        {
            "price_text": "от 1 929 ₽/мес",
            "old_price_text": "-7%",
            "club_price_text": "ON-бонусов: 347 ₽",
            "price_texts": {"attached": [], "other": ["3954067"]},
            "old_price_marked": True,
        }
    ) == (None, None, None)


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_encode_search_query_uses_windows_1251() -> None:
    """OnlineTrade serves windows-1251; UTF-8 Cyrillic causes mojibake and zero results."""
    assert extract.encode_search_query("ноутбук") == "%ED%EE%F3%F2%E1%F3%EA"
    assert (
        extract.build_search_url("ноутбук") == "https://www.onlinetrade.ru/sitesearch.html?query=%ED%EE%F3%F2%E1%F3%EA"
    )
    assert (
        extract.build_search_url("Intel Core i5-14600K")
        == "https://www.onlinetrade.ru/sitesearch.html?query=Intel+Core+i5-14600K"
    )
    # Non-cp1251-only input never produces an empty query string.
    assert extract.encode_search_query("🔥") != ""


def test_parse_rating_text_handles_shapes_and_rejects_counts() -> None:
    assert extract.parse_rating_text("5.0") == 5.0
    assert extract.parse_rating_text("4,8") == 4.8
    assert extract.parse_rating_text("5 звезд по 7 оценкам") == 5.0
    assert extract.parse_rating_text("starsSVG stars4_5") == 4.5
    assert extract.parse_rating_text("1 299") is None
    assert extract.parse_rating_text("9.5") is None
    assert extract.parse_rating_text(True) is None
