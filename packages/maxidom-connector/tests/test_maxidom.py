"""Offline unit & tool-contract tests for maxidom-connector on real captured fixtures."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from maxidom_connector import parser, server
from mcp_core.pacing import host_cooldowns

FIXTURES = Path(__file__).parent / "fixtures"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    server._pacer.reset()
    host_cooldowns().reset()
    monkeypatch.setattr(server, "_min_gap", 0.0)


@pytest.mark.req("R-MAXIDOM-CONNECTOR.hosts")
@pytest.mark.parametrize(
    ("raw", "expected_code"),
    [
        ("1001604252", "1001604252"),
        ("1001605094", "1001605094"),
        ("https://www.maxidom.ru/catalog/dreli-shurupoverty-setevye/1001604252/", "1001604252"),
        ("https://maxidom.ru:443/catalog/laminat-33-klassa/1001605094/", "1001605094"),
        ("http://www.maxidom.ru:80/catalog/laminat-33-klassa/1001605094/", "1001605094"),
        ("0", None),
        ("001001604252", None),
        ("https://evil.example/catalog/laminat/1001605094/", None),
        ("https://api.maxidom.ru/catalog/laminat/1001605094/", None),
        ("https://www.maxidom.ru:8443/catalog/laminat/1001605094/", None),
        ("http://www.maxidom.ru:8080/catalog/laminat/1001605094/", None),
        ("https://www.maxidom.ru./catalog/laminat/1001605094/", None),
        ("https://.maxidom.ru/catalog/laminat/1001605094/", None),
        ("https://www..maxidom.ru/catalog/laminat/1001605094/", None),
        ("https://user:pw@www.maxidom.ru/catalog/laminat/1001605094/", None),
        ("https://www.maxidom.ru/catalog/laminat/1001605094/\n", None),
        ("https://www.maxidom.ru:/catalog/laminat/1001605094/", None),
        ("https://www.maxidom.ru/catalog/laminat/1001605094/\u200b", None),
        ("https://www.maxidom.ru/catalog/laminat/1001605094/\u00ad", None),
        ("https://www.maxidom.ru/catalog/te st/1001605094/", None),
        ("https://www.maxidom.ru/catalog/../1001605094/", None),
    ],
)
def test_extract_code_strict_hosts_and_ports(raw: str, expected_code: str | None) -> None:
    code, _path = parser.extract_code_and_path(raw)
    assert code == expected_code
    assert parser.strict_page_url_path("/catalog/te st/1001605094/", parser.PAGE_HOSTS) is None
    assert parser.strict_page_url_path("https://www.maxidom.ru/catalog/a\u00ad/1001605094/", parser.PAGE_HOSTS) is None


@pytest.mark.req("R-MAXIDOM-CONNECTOR.prices")
def test_comment_stripping_hidden_zero_units_and_oos_clearing() -> None:
    # Real live fixtures carry <!--17 290<sup>99</sup>--> and hidden 0 ₽ placeholders
    drill = parser.parse_search_html(_read("search_drill_live.html"))
    assert drill["total_available"] == 84
    assert drill["items"][0]["price_rub"] == 3550.0
    assert drill["items"][0]["old_price_rub"] is None
    assert drill["items"][0]["price_unit"] == "шт."
    # Third item is the real discounted Sturm drill (4990 vs old 6440)
    disc = drill["items"][2]
    assert disc["product_id"] == "1001538455"
    assert disc["price_rub"] == 4990.0
    assert disc["old_price_rub"] == 6440.0
    assert disc["discount_percent"] == 23

    # Laminate fixture quotes ₽/уп. (NOT confused with ₽/м²!)
    lam = parser.parse_search_html(_read("search_laminat_live.html"))
    assert lam["items"][0]["price_rub"] == 1345.0
    assert lam["items"][0]["price_unit"] == "уп."
    assert lam["items"][1]["price_rub"] == 1595.0
    assert lam["items"][1]["price_unit"] == "уп."
    assert lam["items"][1]["secondary_price_rub"] is None

    # Visible metre price + separate club price + OOS clearing
    visible_html = """
    <html><body><script>var productCount = '2';</script>
    <article class="l-product">
      <a itemprop="url" href="/catalog/laminat/1001999991/"><span itemprop="name">Ламинат тест</span></a>
      <div class="lvl1__product-body-line-info-available">В наличии</div>
      <div class="l-product__price-discount-old">2 000 ₽</div>
      <div class="l-product__price-base"><!--99 999--> 1 600<span>₽/уп.</span></div>
      <div class="l-product__price-metre">800<span>₽/м²</span></div>
      <div class="l-product__price-card">1 488 ₽</div>
    </article>
    <article class="l-product">
      <a itemprop="url" href="/catalog/laminat/1001999992/"><span itemprop="name">Ламинат нет</span></a>
      <div class="lvl1__product-body-line-info-available">Нет в наличии</div>
      <div class="l-product__price-discount-old">2 000 ₽</div>
      <div class="l-product__price-base">1 600<span>₽/уп.</span></div>
      <div class="l-product__price-metre">800<span>₽/м²</span></div>
    </article>
    </body></html>
    """
    parsed = parser.parse_search_html(visible_html)["items"]
    assert parsed[0]["price_rub"] == 1600.0
    assert parsed[0]["price_unit"] == "уп."
    assert parsed[0]["old_price_rub"] == 2000.0
    assert parsed[0]["secondary_price_rub"] == 800.0
    assert parsed[0]["secondary_price_unit"] == "м²"
    assert parsed[0]["club_price_rub"] == 1488.0
    assert parsed[1]["in_stock"] is False
    assert parsed[1]["price_rub"] is None
    assert parsed[1]["old_price_rub"] is None
    assert parsed[1]["discount_percent"] is None
    assert parsed[1]["secondary_price_rub"] is None

    # <sup>2</sup> unit preservation, <sup>99</sup> fractional kopecks, nested <div> in price block, club>=price cleared
    sup_html = """
    <html><body><script>var productCount = '4';</script>
    <article class="l-product">
      <a itemprop="url" href="/catalog/plitka/1001999901/"><span itemprop="name">Плитка м2</span></a>
      <div class="lvl1__product-body-line-info-available">В наличии</div>
      <div class="l-product__price-base">350<span>₽/м<sup>2</sup></span></div>
    </article>
    <article class="l-product">
      <a itemprop="url" href="/catalog/kraska/1001999902/"><span itemprop="name">Краска с копейками</span></a>
      <div class="lvl1__product-body-line-info-available">В наличии</div>
      <div class="l-product__price-base">1 290<sup>99</sup><span>₽/шт.</span></div>
      <div class="l-product__price-card">1 290<sup>99</sup> ₽</div>
    </article>
    <article class="l-product">
      <a itemprop="url" href="/catalog/laminat/1001999903/"><span itemprop="name">Ламинат копейки м2</span></a>
      <div class="lvl1__product-body-line-info-available">В наличии</div>
      <div class="l-product__price-base">350<sup>50</sup><span>₽/м<sup>2</sup></span></div>
    </article>
    <article class="l-product">
      <a itemprop="url" href="/catalog/dreli/1001999904/"><span itemprop="name">Вложенный div</span></a>
      <div class="lvl1__product-body-line-info-available">В наличии</div>
      <div class="l-product__price-base"><div class="inner">450</div><span>₽/шт.</span></div>
    </article>
    </body></html>
    """
    sup_items = parser.parse_search_html(sup_html)["items"]
    assert sup_items[0]["price_rub"] == 350.0 and sup_items[0]["price_unit"] == "м²"
    assert sup_items[1]["price_rub"] == 1290.99 and sup_items[1]["price_unit"] == "шт."
    assert sup_items[1]["club_price_rub"] is None
    assert sup_items[2]["price_rub"] == 350.5 and sup_items[2]["price_unit"] == "м²"
    assert sup_items[3]["price_rub"] == 450.0 and sup_items[3]["price_unit"] == "шт."

    # Card measure with <sup>2</sup> must preserve 'м²'
    sup_card_html = (
        '<html><body><script>var tgConfig = {"product_id":"1001999905","product_name":"Плитка",'
        '"product_price":350,"product_originalPrice":0};</script><h1>Плитка</h1>'
        '<span class="lvl1__product-body-buy-price-measure">₽/м<sup>2</sup></span>'
        '<div class="flypage__product-essence-available-adress-howmuch">В наличии: 5 м²</div></body></html>'
    )
    sup_card = parser.parse_card_html(
        sup_card_html,
        requested_code="1001999905",
        canonical_url="https://www.maxidom.ru/catalog/plitka/1001999905/",
    )
    assert sup_card["price_unit"] == "м²"


@pytest.mark.req("R-MAXIDOM-CONNECTOR.search")
async def test_search_live_fixtures_drill_laminat_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    drill = _read("search_drill_live.html")
    lam = _read("search_laminat_live.html")
    emp = _read("search_empty_live.html")

    async def fake_get(_c: Any, url: str, **_kw: Any) -> tuple[int, str, float | None]:
        if "zzzznonexistent" in url:
            return 200, emp, None
        if "%D0%BB%D0%B0%D0%BC%D0%B8%D0%BD%D0%B0%D1%82" in url:
            return 200, lam, None
        return 200, drill, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)

    res = await server.maxidom_search(query="шуруповерт", limit=3)
    assert res.meta.healthy is True
    assert res.total_available == 84
    assert res.returned == 3
    assert res.items[0].product_id == "1001604252"
    assert res.items[0].price_rub == 3550.0
    assert res.items[2].old_price_rub == 6440.0

    res_lam = await server.maxidom_search(query="ламинат", limit=3)
    assert res_lam.meta.healthy is True
    assert res_lam.items[0].price_unit == "уп."

    res_emp = await server.maxidom_search(query="zzzznonexistent99999xyz")
    assert res_emp.returned == 0
    assert res_emp.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in res_emp.meta.warnings)

    # Drifted page-1 search with total=84 and 0 tiles (even with "результаты поиска" header) must raise ParserDriftError
    drift_page = (
        "<html><body><script>var productCount = '84';</script>"
        "<h1>Результаты поиска по запросу шуруповерт</h1></body></html>"
    )

    async def fake_drift(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, drift_page, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_drift)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.maxidom_search(query="дрейф пусто", page=1)
    assert server._cache.get("search:дрейф пусто:1:12") is None
    res_p9 = await server.maxidom_search(query="дрейф пусто", page=9)
    assert res_p9.returned == 0
    assert res_p9.total_available == 84
    assert res_p9.has_next_page is False


@pytest.mark.req("R-MAXIDOM-CONNECTOR.card")
async def test_card_live_fixtures_discount_laminat_and_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    search_drill = _read("search_drill_live.html")
    card_drill = _read("card_drill_live.html")
    card_disc = _read("card_discount_live.html")
    card_lam = _read("card_laminat_live.html")
    emp = _read("search_empty_live.html")

    async def fake_get(_c: Any, url: str, **_kw: Any) -> tuple[int, str, float | None]:
        if "/search/catalog/?q=1001604252" in url:
            return 200, search_drill, None
        if "/search/catalog/?q=999999999" in url:
            return 200, emp, None
        if "/catalog/dreli-shurupoverty-setevye/1001604252/" in url:
            return 200, card_drill, None
        if "/catalog/dreli-shurupoverty-akkumulyatornye/1001538455/" in url:
            return 200, card_disc, None
        if "/catalog/laminat-33-klassa/1001605094/" in url:
            return 200, card_lam, None
        if "/catalog/wrong/1001999999/" in url:
            return 200, card_drill, None
        return 404, "Not Found", None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)

    c1 = await server.maxidom_card("1001604252")
    assert c1.meta.healthy is True
    assert c1.product_id == "1001604252"
    assert c1.mpn == "220.1.1.00"
    assert c1.brand == "ИНТЕРСКОЛ"
    assert c1.price_rub == 3550.0
    assert c1.price_unit == "шт."
    assert len(c1.specs) >= 5

    c2 = await server.maxidom_card("https://www.maxidom.ru/catalog/dreli-shurupoverty-akkumulyatornye/1001538455/")
    assert c2.price_rub == 4990.0
    assert c2.old_price_rub == 6440.0
    assert c2.discount_percent == 23

    c3 = await server.maxidom_card("https://www.maxidom.ru/catalog/laminat-33-klassa/1001605094/")
    assert c3.price_rub == 1595.0
    assert c3.price_unit == "уп."
    assert c3.in_stock is True

    # Real rendered OOS card (outside Vue <template v-else>) must clear price & stay healthy with info: warning
    oos_card_html = (
        '<html><body><script>var tgConfig = {"product_id":"1001888888","product_name":"Товар OOS",'
        '"product_price":4200,"product_originalPrice":5000};</script>'
        '<h1>Товар OOS</h1><div class="flypage__avail">Товар недоступен к продаже</div></body></html>'
    )
    oos_parsed = parser.parse_card_html(
        oos_card_html,
        requested_code="1001888888",
        canonical_url="https://www.maxidom.ru/catalog/dreli/1001888888/",
    )
    assert oos_parsed["in_stock"] is False
    assert oos_parsed["price_rub"] is None
    assert oos_parsed["old_price_rub"] is None
    assert oos_parsed["discount_percent"] is None

    with pytest.raises(ToolError, match="not_found"):
        await server.maxidom_card("999999999")

    with pytest.raises(ToolError, match="parser_drift"):
        await server.maxidom_card("https://www.maxidom.ru/catalog/wrong/1001999999/")
    assert server._cache.get("card:1001999999") is None


@pytest.mark.req("R-MAXIDOM-CONNECTOR.cooldown", "R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_429_cooldown_fast_fails_and_clears_on_200(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fail_429(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        nonlocal calls
        calls += 1
        return 429, "Too Many Requests", 35.0

    monkeypatch.setattr(server, "_get_html_with_retries", fail_429)
    with pytest.raises(ToolError, match="rate_limited"):
        await server.maxidom_search(query="шуруповерт")
    assert server._pacer.consecutive_refusals == 1
    assert host_cooldowns().remaining(server.FETCH_HOST) > 0

    calls_before = calls
    with pytest.raises(ToolError, match="rate_limited"):
        await server.maxidom_search(query="ламинат")
    assert calls == calls_before

    host_cooldowns().clear(server.FETCH_HOST)

    # HTTP 200 unparseable HTML drift must NOT reset consecutive_refusals
    async def drift_200(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, "<html><body>broken template</body></html>", None

    monkeypatch.setattr(server, "_get_html_with_retries", drift_200)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.maxidom_search(query="дрейф200")
    assert server._pacer.consecutive_refusals == 1

    drill = _read("search_drill_live.html")

    async def ok_get(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, drill, None

    monkeypatch.setattr(server, "_get_html_with_retries", ok_get)
    res = await server.maxidom_search(query="шуруповерт")
    assert res.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0
    assert host_cooldowns().active(server.FETCH_HOST) is None


@pytest.mark.req("R-MAXIDOM-CONNECTOR.cache")
async def test_all_oos_search_healthy_and_drift_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    oos_html = (
        '<html><body><script>var productCount = "1";</script><article class="l-product">'
        '<a itemprop="url" href="/catalog/dreli/1001999991/"><span itemprop="name">Товар OOS</span></a>'
        '<div class="lvl1__product-body-line-info-available">Нет в наличии</div>'
        '<div class="l-product__price-base">1 000<span>₽/шт.</span></div></article></body></html>'
    )
    drift_html = (
        '<html><body><script>var productCount = "1";</script><article class="l-product">'
        '<a itemprop="url" href="/catalog/dreli/1001999992/"><span itemprop="name">Товар без цены</span></a>'
        '<div class="lvl1__product-body-line-info-available">В наличии</div>'
        '<div class="l-product__price-base"><span>₽/шт.</span></div></article></body></html>'
    )

    async def fake_get(_c: Any, url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, oos_html if "oos" in url else drift_html, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)
    r_oos = await server.maxidom_search(query="oos item")
    assert r_oos.meta.healthy is True
    assert r_oos.items[0].price_rub is None
    assert any(w.startswith("info:all_out_of_stock") for w in r_oos.meta.warnings)

    r_drift = await server.maxidom_search(query="drift item")
    assert r_drift.meta.healthy is False
    assert server._cache.get("search:drift item:1:12") is None


@pytest.mark.req("R-MAXIDOM-CONNECTOR.walls")
async def test_dormant_smartcaptcha_passes_while_active_wall_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    healthy_with_dormant = _read("search_drill_live.html").replace(
        "</head>", '<script src="https://smartcaptcha.yandexcloud.net/captcha.js"></script></head>'
    )
    active_wall = (
        '<html><head><title>Вы не робот?</title></head><body><form action="/showcaptcha"></form></body></html>'
    )

    assert parser.looks_like_challenge(healthy_with_dormant) is False
    assert parser.looks_like_challenge(active_wall) is True

    async def fake_get(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, active_wall, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)
    with pytest.raises(ToolError, match="challenge_required"):
        await server.maxidom_search(query="шуруповерт")
    assert len(server._cache) == 0


@pytest.mark.req("R-MAXIDOM-CONNECTOR.card")
def test_linear_html_parsing_immune_to_unclosed_tag_redos() -> None:
    import time

    hostile_card = 'flypage__product-essence-character-name">x</span>' * 5000
    t0 = time.perf_counter()
    with pytest.raises(ValueError, match="missing product_id"):
        parser.parse_card_html(
            hostile_card,
            requested_code="1001604252",
            canonical_url="https://www.maxidom.ru/catalog/a/1001604252/",
        )
    assert (time.perf_counter() - t0) < 0.25

    hostile_search = '<article class="l-product">' * 5000
    t1 = time.perf_counter()
    with pytest.raises(ValueError, match="zero product tiles"):
        parser.parse_search_html(hostile_search)
    assert (time.perf_counter() - t1) < 0.25


@pytest.mark.req("R-MAXIDOM-CONNECTOR.selfcheck")
async def test_selfcheck_bypasses_cache_and_gates_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.set("search:шуруповерт:1:5", _read("search_empty_live.html"))
    drill = _read("search_drill_live.html")
    card_drill = _read("card_drill_live.html")
    calls = 0

    async def fake_get(_c: Any, url: str, **_kw: Any) -> tuple[int, str, float | None]:
        nonlocal calls
        calls += 1
        if "/catalog/dreli-shurupoverty-setevye/1001604252/" in url:
            return 200, card_drill, None
        return 200, drill, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)
    verdict = await server.maxidom_selfcheck()
    assert calls == 3
    assert verdict.status == "success"
    assert verdict.checks["search"].state == "healthy"
    assert verdict.checks["card"].state == "healthy"
    assert "maxidom_selfcheck" not in {t.name for t in await server.mcp.list_tools()}
