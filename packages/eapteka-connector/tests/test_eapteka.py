"""Offline parser, server, cache, security and selfcheck tests for EApteka (eapteka.ru)."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import httpx
import pytest
from eapteka_connector import parser, server
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.transport.http_tier import RateLimiter

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))
    monkeypatch.setattr(server, "_limiter", RateLimiter(min_gap_s=0.0))


@pytest.mark.req("R-EAPTEKA-CONNECTOR.prices")
def test_parse_search_captured_excludes_nav_decoys_and_parses_prices_and_mnn() -> None:
    items, total, has_next, warnings = parser.parse_search_html(_read("search_ibuprofen400_live.html"))
    assert warnings == []
    assert total == 53
    assert has_next is True
    assert len(items) == 4
    # Nav bestseller decoy id227167 (Мирамистин 468 RUB) MUST NOT leak into search results!
    assert all(it.goods_id != "227167" for it in items)

    first = items[0]
    assert first.goods_id == "517876"
    assert first.title == "МИГ 400 таблетки покрыт.плен.об. 400 мг 10 шт"
    assert first.dosage == "400 мг"
    assert first.pack_count == 10
    assert first.active_substance == "Ибупрофен"
    assert first.brand == "МИГ"
    assert first.manufacturer == "Новартис Нева ООО, Россия"
    assert first.prescription_required is False
    assert first.price_rub == 81.0
    assert first.old_price_rub is None
    assert first.in_stock is True
    assert first.url == "https://www.eapteka.ru/goods/id517876/"

    # Item 1 is 20-pack at 153 RUB (never conflated with 10-pack at 81 RUB)
    assert items[1].goods_id == "209706"
    assert items[1].pack_count == 20
    assert items[1].price_rub == 153.0

    # Item 2 is discounted (114 RUB, old 136 RUB)
    disc = items[2]
    assert disc.goods_id == "519998"
    assert disc.price_rub == 114.0
    assert disc.old_price_rub == 136.0
    assert disc.manufacturer == "Шрея Лайф Саенсиз Пвт.Лтд, Индия"


@pytest.mark.req("R-EAPTEKA-CONNECTOR.prices")
def test_parse_search_empty_drops_nav_decoys() -> None:
    items, total, has_next, warnings = parser.parse_search_html(_read("search_empty_live.html"))
    assert items == []
    assert total == 0
    assert has_next is False
    assert warnings == []


@pytest.mark.req("R-EAPTEKA-CONNECTOR.prices")
def test_parse_cards_captured_handles_unrated_zero_and_discounted() -> None:
    card0, warns0 = parser.parse_card_html(_read("card_mig400_517876_live.html"), expected_id="517876")
    assert warns0 == []
    assert card0.goods_id == "517876"
    assert card0.price_rub == 81.0
    assert card0.old_price_rub is None
    assert card0.in_stock is True
    assert card0.active_substance == "Ибупрофен"
    assert card0.manufacturer == "Новартис Нева ООО, Россия"
    assert card0.brand == "МИГ"
    assert card0.prescription_required is False
    assert card0.shelf_life_label == "Длинный срок"
    # Upstream itemRating=0, itemCount=0 -> rating MUST be None, never 0!
    assert card0.rating is None
    assert card0.review_count == 0

    card1, warns1 = parser.parse_card_html(_read("card_ibuprofen_519998_live.html"), expected_id="519998")
    assert warns1 == []
    assert card1.goods_id == "519998"
    assert card1.price_rub == 114.0
    assert card1.old_price_rub == 136.0
    assert card1.rating == 5.0
    assert card1.review_count == 2


@pytest.mark.req("R-EAPTEKA-CONNECTOR.isolation")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("517876", "517876"),
        ("id517876", "517876"),
        ("https://www.eapteka.ru/goods/id517876/", "517876"),
        ("https://eapteka.ru/goods/id517876", "517876"),
        ("0", None),
        ("00517876", None),
        ("https://example.com/goods/id517876/", None),
        ("https://www.eapteka.ru@example.com/goods/id517876/", None),
        ("http://127.0.0.1:9222/json/version", None),
        ("file:///c:/windows/win.ini", None),
        ("https://www.eapteka.ru/search/?q=test", None),
        ("https://www.eapteka.ru/goods/../personal/cart/", None),
    ],
)
def test_parse_goods_input_validation(raw: str, expected: str | None) -> None:
    assert parser.parse_goods_input(raw) == expected


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_mcp_tool_surface_annotations_and_guides() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    assert names == {"eapteka_search", "eapteka_card"}
    assert "eapteka_selfcheck" not in names
    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        desc = tool.description or ""
        assert len(desc) <= 1_600
        assert f"Full field list and error codes: `guide://eapteka/{tool.name}`." in desc


@pytest.mark.req("R-EAPTEKA-CONNECTOR.isolation")
async def test_search_uses_pagen1_and_caches_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = _read("search_ibuprofen400_live.html")
    calls: list[dict[str, Any]] = []

    async def fake_raw(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str]:
        calls.append({"url": url, "params": params})
        return 200, fx

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    r1 = await server.eapteka_search(query="ибупрофен 400", page=1)
    r2 = await server.eapteka_search(query="ибупрофен 400", page=1)
    assert r1.count == 4 and r1.meta.healthy is True and r2.count == 4
    assert len(calls) == 1
    assert calls[0]["params"] == {"q": "ибупрофен 400"}
    await server.eapteka_search(query="ибупрофен 400", page=2)
    assert calls[1]["params"] == {"q": "ибупрофен 400", "PAGEN_1": 2}


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_drift_response_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    good = _read("search_ibuprofen400_live.html")
    n = 0

    async def flaky_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal n
        n += 1
        return (200, "<html><body>broken</body></html>") if n == 1 else (200, good)

    monkeypatch.setattr(server, "_request_raw", flaky_raw)
    with pytest.raises(ToolError) as exc:
        await server.eapteka_search(query="ибупрофен 400")
    assert json.loads(str(exc.value))["error"] == "parser_drift"
    assert len(server._cache) == 0
    res = await server.eapteka_search(query="ибупрофен 400")
    assert res.meta.healthy is True and len(server._cache) == 1 and n == 2


@pytest.mark.req("R-ERRORS")
async def test_timeout_mapped_to_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    class _TimeoutClient:
        async def __aenter__(self) -> _TimeoutClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def build_request(self, method: str, url: str, params: Any = None, headers: Any = None) -> httpx.Request:
            return httpx.Request(method, url, params=params, headers=headers)

        async def send(self, request: httpx.Request, stream: bool = False) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

    monkeypatch.setattr(server, "build_client", lambda **kw: _TimeoutClient())
    monkeypatch.setattr(server._settings, "net_retries", 0)
    with pytest.raises(ToolError) as exc:
        await server.eapteka_search(query="ибупрофен 400")
    assert json.loads(str(exc.value))["error"] == "timeout"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_uncached_and_price_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    search_fx = _read("search_ibuprofen400_live.html")
    card_fx = _read("card_mig400_517876_live.html")
    calls = 0

    async def fake_raw(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str]:
        nonlocal calls
        calls += 1
        return (200, search_fx) if "/search/" in url else (200, card_fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    r1 = await server.eapteka_selfcheck()
    assert r1.status == "success"
    assert r1.checks["search"].state == "healthy"
    assert r1.checks["card"].state == "healthy"
    assert len(server._cache) == 0
    await server.eapteka_selfcheck()
    assert calls == 4

    stripped = (
        search_fx.replace('"itemPrice":81', '"itemPrice":0')
        .replace('"itemPrice":153', '"itemPrice":0')
        .replace('"itemPrice":114', '"itemPrice":0')
        .replace('"itemPrice":371', '"itemPrice":0')
        .replace('data-price="81"', 'data-price="0"')
        .replace('data-price="153"', 'data-price="0"')
        .replace('data-price="114"', 'data-price="0"')
        .replace('data-price="371"', 'data-price="0"')
        .replace('content="81"', 'content="0"')
        .replace('content="153"', 'content="0"')
        .replace('content="114"', 'content="0"')
        .replace('content="371"', 'content="0"')
    )

    async def priceless(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, stripped

    monkeypatch.setattr(server, "_request_raw", priceless)
    r2 = await server.eapteka_selfcheck()
    assert r2.status == "drift_detected"
    assert r2.checks["search"].reason == "no_prices"


@pytest.mark.req("R-EAPTEKA-CONNECTOR.prices")
def test_search_excludes_trailing_recommendations_after_listing_close() -> None:
    fx = _read("search_ibuprofen400_live.html")
    rec_article = (
        '<section class="recommendations">'
        '<article class="listing-card" data-xml-id="999999">'
        '<a class="listing-card__title-link" href="/goods/id999999/">Рекомендация-ловушка 500 мг</a>'
        '<span class="listing-card__price-new" data-price="999">999 ₽</span>'
        '<button data-oldma-offer=\'{"itemId":999999,"itemName":"Рекомендация-ловушка 500 мг","itemPrice":999,"itemStock":true}\'></button>'
        "</article></section>"
    )
    mutated = fx.replace("</body>", f"{rec_article}</body>")
    items, total, has_next, warnings = parser.parse_search_html(mutated, page=1)
    assert warnings == []
    assert total == 53
    assert has_next is True
    assert [it.goods_id for it in items] == ["517876", "209706", "519998", "521594"]
    assert all(it.goods_id != "999999" for it in items)


@pytest.mark.req("R-EAPTEKA-CONNECTOR.prices")
def test_card_parses_nested_personal_price_image_and_checks_expected_id() -> None:
    fx = _read("card_mig400_517876_live.html")
    mutated = fx.replace(
        "<title>eapteka id517876</title>",
        '<title>eapteka id517876</title><meta property="og:image" content="https://cdn.eapteka.ru/img/517876.jpg">',
    ).replace(
        '<div class="offer-tools__personal-price-wrap ">\n                                            </div>',
        '<div class="offer-tools__personal-price-wrap ">'
        '<div class="label">Персональная цена со скидкой 10%</div>'
        '<div class="val">72 ₽</div>'
        "</div>",
    )
    card, warnings = parser.parse_card_html(mutated, expected_id="517876")
    assert warnings == []
    assert card.price_rub == 81.0
    assert card.personal_price_rub == 72.0
    assert card.image_url == "https://cdn.eapteka.ru/img/517876.jpg"

    with pytest.raises(ValueError, match="mismatch"):
        parser.parse_card_html(fx, expected_id="999999")


@pytest.mark.req("R-EAPTEKA-CONNECTOR.prices")
async def test_dosage_percent_and_all_oos_search_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    assert parser.parse_title_pharmacy_facts("Гидрокортизон мазь 1%")[0] == "1%"
    assert parser.parse_title_pharmacy_facts("Диклофенак гель 5% 50 г")[0] == "5%"
    assert parser.parse_title_pharmacy_facts("Хлоргексидин раствор 0,05% 100 мл")[0] == "0,05%"

    oos_html = (
        '<div class="listing cc-group" data-total="1">'
        '<article class="listing-card" data-xml-id="517876">'
        '<a class="listing-card__title-link" href="/goods/id517876/">МИГ 400 таблетки 400 мг 10 шт</a>'
        '<link itemprop="availability" href="http://schema.org/OutOfStock">'
        '<button data-oldma-offer=\'{"itemId":517876,"itemName":"МИГ 400 таблетки 400 мг 10 шт","itemPrice":81,"itemStock":false}\'></button>'
        "</article></div>"
    )

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, oos_html

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.eapteka_search(query="редкий препарат")
    assert res.count == 1
    assert res.items[0].in_stock is False
    assert res.items[0].price_rub is None
    assert res.meta.healthy is True
    assert any(w.startswith("info:all_out_of_stock") for w in res.meta.warnings)
