"""DOM tests for the OnlineTrade product card extractor on real captured markup.

``fixtures/card.html`` is trimmed verbatim product-card markup captured on
2026-12-04 from
https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html
(provenance: ``fixtures/card.provenance.json``).

Three real traps live verbatim in this capture:
  1. ON-бонусов (`347 ₽`) sits inside `.ic__hasSet__onbonus` with the amount in
     a child `<span class="black nowrap">347 ₽</span>` carrying no bonus word;
  2. Strikethrough `24 949 ₽` precedes the actual `23 149 ₽` in DOM order;
  3. `#tabs_accessories` holds recommendation `.indexGoods__item` tiles (459 ₽
     thermal paste, etc.) with their own `<span class="price regular">` and
     `Купить` buttons.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError
from mcp_core.domtest import JsdomUnavailable, run_extractor
from onlinetrade_connector import extract, server

FIXTURE = Path(__file__).parent / "fixtures" / "card.html"
PRODUCT_URL = (
    "https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/"
    "protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html"
)


def _extract(js_source: str, page_url: str = PRODUCT_URL) -> dict:
    try:
        return run_extractor(js_source, FIXTURE, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


def _extract_inline(html: str, page_url: str = PRODUCT_URL) -> dict:
    source = (
        "() => { document.documentElement.innerHTML = "
        + json.dumps(html)
        + "; return ("
        + server._CARD_EXTRACT_JS
        + ")(); }"
    )
    return _extract(source, page_url=page_url)


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_card_fixture_parses_exact_ground_truth_in_jsdom() -> None:
    payload = _extract(server._CARD_EXTRACT_JS)
    assert payload["servicepipe_wall"] is False
    assert payload["not_found"] is False

    card, warnings = extract.card_from_payload(payload, requested_id="3954067", fallback_url=PRODUCT_URL, tier="cdp")
    assert warnings == []
    assert card.product_id == "3954067"
    assert card.title == "Процессор INTEL Core i5-14600KF LGA1700 OEM"
    assert card.price_rub == 23149.0
    assert card.old_price_rub == 24949.0
    assert card.club_price_rub is None
    assert card.mpn == "CM8071504821014"
    assert card.rating == 5.0
    assert card.review_count == 7
    assert card.is_available is True
    assert card.url == PRODUCT_URL


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_card_excludes_on_bonus_and_recommendation_rail_prices() -> None:
    payload = _extract(server._CARD_EXTRACT_JS)
    candidates = payload["price_texts"]["attached"] + payload["price_texts"]["other"]
    assert all("347" not in c for c in candidates), f"ON-bonus leaked: {candidates}"
    assert all("459" not in c for c in candidates), f"recommendation price leaked: {candidates}"
    assert all("24 949" not in c for c in candidates), f"old price leaked into fallback attached: {candidates}"
    assert payload["old_price_text"] == "24 949 ₽"


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_card_fallback_reads_actual_price_when_meta_and_actual_selector_disappear() -> None:
    """If itemprop='price' and .catalog__displayedItem__actualPrice both move,
    price_texts.attached[0] must still yield 23 149 ₽, never 24 949 ₽ or 347 ₽."""
    payload = _extract(server._CARD_EXTRACT_JS)
    stripped = {**payload, "price_meta": None, "price_text": None}
    price, old_price, club_price = extract.tile_prices(stripped)
    assert price == 23149.0
    assert old_price == 24949.0
    assert club_price is None


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_out_of_stock_card_never_steals_recommendation_price_or_buy_button() -> None:
    html = """
    <head><title>Снят с продажи</title></head>
    <body>
      <div class="productPage" id="goods_content">
        <h1 itemprop="name">Процессор снятый с продажи</h1>
        <div class="catalog__displayedItem__storeCode"><span>Код товара: </span>1234567</div>
        <div class="productPage__offer" itemprop="offers">
          <div class="productPage__offerInfo">
            <span>Нет в наличии</span>
            <link itemprop="availability" href="http://schema.org/OutOfStock">
          </div>
        </div>
        <div id="tabs_accessories">
          <div class="indexGoods__item">
            <a class="indexGoods__item__name" href="/catalogue/c1/b/paste-1651542.html">Термопаста</a>
            <div class="indexGoods__item__price"><span class="price regular">459 ₽</span></div>
            <div class="indexGoods__item__manage"><a data-handler="buy" class="button__orange">Купить</a></div>
          </div>
        </div>
      </div>
    </body>
    """
    payload = _extract_inline(html)
    card, warnings = extract.card_from_payload(payload, requested_id="1234567", fallback_url=PRODUCT_URL, tier="cdp")
    assert card.title == "Процессор снятый с продажи"
    assert card.price_rub is None
    assert card.old_price_rub is None
    assert card.is_available is False
    assert warnings == []


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_card_separates_club_price_from_regular_price() -> None:
    html = """
    <head><title>Club test</title></head>
    <body>
      <div class="productPage" id="goods_content">
        <h1 itemprop="name">Накопитель SSD Club Test</h1>
        <div class="productPage__offer" itemprop="offers">
          <div class="productPage__priceCover">
            <div class="catalog__displayedItem__actualPrice">
              <span class="js__actualPrice"><span itemprop="price" content="15990">15 990</span> ₽</span>
            </div>
            <div class="catalog__displayedItem__clubPrice">Клубная цена: <span>14 490 ₽</span></div>
          </div>
          <link itemprop="availability" href="http://schema.org/InStock">
        </div>
      </div>
    </body>
    """
    payload = _extract_inline(html)
    card, warnings = extract.card_from_payload(payload, requested_id="7654321", fallback_url=PRODUCT_URL, tier="cdp")
    assert card.price_rub == 15990.0
    assert card.club_price_rub == 14490.0
    assert card.is_available is True
    assert warnings == []


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_card_with_club_price_only_keeps_regular_price_none() -> None:
    html = """
    <head><title>Club only</title></head>
    <body>
      <div class="productPage" id="goods_content">
        <h1 itemprop="name">Товар только по клубной цене</h1>
        <div class="productPage__offer" itemprop="offers">
          <div class="catalog__displayedItem__clubPrice"><span>14 490 ₽</span></div>
          <link itemprop="availability" href="http://schema.org/InStock">
        </div>
      </div>
    </body>
    """
    payload = _extract_inline(html)
    card, warnings = extract.card_from_payload(payload, requested_id="7654321", fallback_url=PRODUCT_URL, tier="cdp")
    assert card.price_rub is None
    assert card.club_price_rub == 14490.0
    assert any(w.startswith("club_price_only:") for w in warnings)


def test_card_extractor_uses_text_content_not_inner_text() -> None:
    code = "\n".join(line.split("//")[0] for line in server._CARD_EXTRACT_JS.splitlines())
    assert "innerText" not in code
    assert "textContent" in code


@pytest.mark.parametrize(
    ("html", "page_url"),
    [
        (
            "<head><title></title></head><body><h1>Разверните картинку правильно</h1>"
            '<script src="./sp_rotated_captcha/js/bundle.js"></script></body>',
            "https://www.onlinetrade.ru/xpvnsulc/?back_location=https%3A%2F%2Fwww.onlinetrade.ru%2F",
        ),
        (
            '<head><title></title><script src="https://servicepipe.tech/loaders/x.js"></script></head>'
            '<body><div id="id_captcha_frame_div"></div></body>',
            PRODUCT_URL,
        ),
    ],
)
@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_card_extractor_detects_servicepipe_walls_and_clears_title(html: str, page_url: str) -> None:
    payload = _extract_inline(html, page_url=page_url)
    assert payload["title"] is None
    assert payload["servicepipe_wall"] is True
    assert server._is_servicepipe_wall(payload) is True


def test_card_extractor_ignores_wall_words_in_product_name() -> None:
    payload = _extract_inline(
        '<head><title>Онлайн Трейд</title></head><body><div id="goods_content">'
        '<h1 itemprop="name">Книга ServicePipe Доступ ограничен</h1></div></body>'
    )
    assert payload["title"] == "Книга ServicePipe Доступ ограничен"
    assert payload["servicepipe_wall"] is False
    assert server._is_servicepipe_wall(payload) is False


@pytest.mark.parametrize(
    "html",
    [
        '<head><title>Онлайн Трейд</title></head><body><div id="main_area"><h1>Страница не найдена</h1></div></body>',
        '<head><title>Ошибка 404 — Онлайн Трейд</title></head><body><div id="main_area"><h1>404</h1></div></body>',
        '<head><title>Онлайн Трейд</title></head><body><div id="main_area"><h1>Товар не найден</h1></div></body>',
    ],
)
@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_card_404_h1_sets_not_found_clears_title_and_never_caches(
    monkeypatch: pytest.MonkeyPatch, html: str
) -> None:
    payload = _extract_inline(html, page_url="https://www.onlinetrade.ru/catalogue/p-9999999.html")
    assert payload["servicepipe_wall"] is False
    assert payload["not_found"] is True
    assert payload["title"] is None

    async def render(url: str, extract_js: str, wait_ms: int, ctx) -> dict:
        return dict(payload)

    monkeypatch.setattr(server, "_cdp_render", render)
    with pytest.raises(ToolError) as caught:
        await server.onlinetrade_card("9999999")
    assert json.loads(str(caught.value))["error"] == "not_found"
    assert len(server._cache) == 0


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_card_with_buy_block_and_404_words_in_title_is_not_treated_as_not_found() -> None:
    html = """
    <head><title>Книга Страница не найдена</title></head>
    <body>
      <div class="productPage" id="goods_content">
        <h1 itemprop="name">Книга Страница не найдена</h1>
        <div class="productPage__offer" itemprop="offers">
          <div class="catalog__displayedItem__actualPrice">
            <span class="js__actualPrice"><span itemprop="price" content="990">990</span> ₽</span>
          </div>
          <link itemprop="availability" href="http://schema.org/InStock">
        </div>
      </div>
    </body>
    """
    payload = _extract_inline(html)
    assert payload["not_found"] is False
    assert payload["title"] == "Книга Страница не найдена"
    card, warnings = extract.card_from_payload(payload, requested_id="7777777", fallback_url=PRODUCT_URL, tier="cdp")
    assert card.price_rub == 990.0
    assert warnings == []
