"""Offline Ozon open-card contracts. No navigation or real browser."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp.exceptions import ToolError
from mcp_core.transport import chrome_cdp
from ozon_connector import server

URL = "https://www.ozon.ru/product/example-123/"


@pytest.fixture
def opened(monkeypatch):
    monkeypatch.setenv("OZON_OPEN_CARD_SKU", "123")
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
    payload = {
        "sku": "123",
        "title": "Example",
        "price": {"price": "150 ₽", "cardPrice": "100 ₽", "isAvailable": True},
        "name": "Store",
        "ids": ["42"],
        "about": ["EXAMPLE TRADING FZCO", "123456789012345"],
    }
    page = SimpleNamespace(url=URL, evaluate=AsyncMock(return_value=payload))
    context = SimpleNamespace(pages=[page])

    @asynccontextmanager
    async def attached():
        yield SimpleNamespace(contexts=[context])

    monkeypatch.setattr(chrome_cdp, "_attach_browser", attached)
    blocked = AsyncMock(side_effect=AssertionError("unexpected network fallback"))
    monkeypatch.setattr(server, "_fetch_composer", blocked)
    monkeypatch.setattr(server.official_api, "try_card", blocked)
    yield context, payload
    blocked.assert_not_awaited()


@pytest.mark.req("R-OZON-SELLER.open-card")
async def test_open_card_to_matching_seller(opened):
    context, _ = opened
    product = await server.ozon_card("123")
    assert product.price == 150 and product.card_price == 100 and product.is_available
    assert product.seller.seller_id == 42 and product.tier_used == "cdp_open_card"
    result = await server.ozon_seller(product.seller.seller_id)
    assert result.full_name == "EXAMPLE TRADING FZCO" and result.ogrn is None
    assert result.tier_used == product.tier_used
    assert context.pages[0].evaluate.await_count == 2
    with pytest.raises(ToolError, match="not_found"):
        await server.ozon_seller(43)


@pytest.mark.req("R-OZON-SELLER.open-card")
async def test_open_card_fails_closed(opened, monkeypatch):
    context, payload = opened
    page = context.pages[0]
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("456")
    page.url = "https://www.ozon.ru.evil.invalid/product/123/"
    with pytest.raises(ToolError, match="not_found"):
        await server.ozon_card("123")
    page.url = URL
    context.pages.append(page)
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("123")
    context.pages.pop()
    page.evaluate.assert_not_awaited()
    payload["ids"].append("43")
    assert (await server.ozon_card("123")).seller.seller_id is None
    with pytest.raises(ToolError, match="not_found"):
        await server.ozon_seller(42)
    payload["ids"] = ["42"]
    payload["sku"] = "321"
    with pytest.raises(ToolError, match="parser_drift"):
        await server.ozon_seller(42)
    monkeypatch.setenv("OZON_API_MODE", "official")
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("123")


@pytest.mark.req("R-OZON-SELLER.open-card", "R-NO-PERSONAL-DATA")
async def test_open_card_never_echoes_contact_or_driver_detail(opened):
    context, payload = opened
    payload["about"] = ["ООО Тест улица Лесная 1", "ИНН 0123456789"]
    result = await server.ozon_seller(42)
    assert result.full_name is None and "Лесная" not in result.model_dump_json()
    context.pages[0].evaluate.side_effect = ValueError("hidden@private.invalid")
    for call in (server.ozon_card("123"), server.ozon_seller(42)):
        with pytest.raises(ToolError) as caught:
            await call
        assert json.loads(str(caught.value))["error"] == "transport_down"
        assert "hidden@" not in str(caught.value)


@pytest.mark.req("R-OZON-SELLER.open-card")
@pytest.mark.parametrize("sku", ["0", " 123", "", "123/profile"])
async def test_bad_opt_in_does_not_enable_a_different_transport(monkeypatch, opened, sku):
    context, _ = opened
    monkeypatch.setenv("OZON_OPEN_CARD_SKU", sku)
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("123")
    context.pages[0].evaluate.assert_not_awaited()


@pytest.mark.req("R-OZON-SELLER.open-card", "R-HEALTH-CONTRACT")
async def test_challenge_and_customs_are_not_silent_success(opened, monkeypatch):
    _, payload = opened
    payload["duty"] = {"params": {"mode": "customsDuty"}, "textRs": [{"content": "~50 ₽"}]}
    product = await server.ozon_card("123")
    assert product.customs_duty_rub == 50 and not product.meta.healthy
    payload["challenge"] = True
    with pytest.raises(ToolError, match="challenge_required"):
        await server.ozon_seller(42)
    monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", False)
    with pytest.raises(ToolError, match="bad_request"):
        await server.ozon_card("123")


@pytest.mark.req("R-OZON-SELLER.open-card", "R-NO-PERSONAL-DATA")
def test_open_card_projection_from_synthetic_html(tmp_path):
    from html import escape

    from mcp_core.domtest import JsdomUnavailable, run_extractor
    from ozon_connector.open_card import EXTRACT
    from ozon_connector.seller import parse_about

    title = {"text": "О магазине"}
    badge = {"common": {"action": {"params": {"sellerId": "42"}}}}
    items = [
        {"type": "text", "content": "EXAMPLE FZCO"},
        {"type": "newLine"},
        {"type": "text", "content": "Address: private"},
        {"type": "newLine"},
        {"type": "text", "content": "123456789012345"},
        {"type": "newLine"},
        {"type": "text", "content": "ИНН 0123456789"},
    ]
    seller = {
        "sellerCell": {"centerBlock": {"title": {"text": "Store"}}, "id": 97},
        "header": {"badge": {"subscribed": badge}},
        "trustFactors": [{"title": title, "tooltip": {"title": title, "subtitle": items}}],
    }
    widgets = {
        "webStickyProducts": {"sku": 123, "name": "Product", "seller": {"name": "Store", "link": "/seller/test-98/"}},
        "webCurrentSeller": seller,
        "webRecommendedSeller": {"sellerId": 99},
        "webProductHeading": {"title": "Product"},
        "webPrice": {"price": "150 ₽", "cardPrice": "100 ₽", "isAvailable": True},
    }
    path = tmp_path / "page.html"

    def project():
        html = f'<link rel="canonical" href="{URL}"><h1>Product</h1>Store О магазине<div data-widget="webPrice">150 ₽ 100 ₽</div><div data-widget="webAddToCart">В корзину</div>'
        for key, widget in widgets.items():
            html += f'<div id="state-{key}-1" data-state="{escape(json.dumps(widget))}"></div>'
        path.write_text(html, encoding="utf-8")
        js = "() => (" + EXTRACT + ')({sku:"123",disclosure:true})'
        try:
            return run_extractor(js, path, page_url=URL)
        except JsdomUnavailable as exc:
            pytest.skip(str(exc))

    result = project()
    assert result["ids"] == ["42"]
    assert result["about"] == ["EXAMPLE FZCO", "ИНН 0123456789"]
    assert parse_about(result["about"]) == ({"full_name": "EXAMPLE FZCO", "inn": "0123456789"}, [])
    assert "private" not in json.dumps(result)
    widgets["webPrice"]["price"] = "50 ₽"
    assert project() is None
    widgets["webPrice"]["price"] = "150 ₽"
    widgets["webStickyProducts"]["sku"] = 456
    assert project() is None
